"""統合でのWI 1件ごとの扱い。

commitの`WI:`の行とWIの状態から決め、違う時だけ担当が`atk lane submit`のオプションで指定する。
1つに決まらない時は、推測で採用せずに止める。  pyfltr: allow-comment
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib
import shlex
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Literal, NotRequired, TypedDict

from agent_toolkit._atk import lane_deferred, lane_integration_steps, lane_records
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.run_command import atk_script
from agent_toolkit._atk.wi import add_validation, entries, sync
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_PROCESSING, WI_STATE_REJECTED, WI_TYPE_UWI
from agent_toolkit._atk.wi.mutations import transition_preflight
from agent_toolkit._common import atomic_file
from agent_toolkit._common.rejection import Check
from agent_toolkit._plan import locations

type Treatment = Literal["adopt", "observe", "continue", "reject", "return", "untouched", "done"]

LABELS: dict[Treatment, str] = {
    "adopt": "採用",
    "observe": "観測待ち",
    "continue": "続ける",
    "reject": "不採用",
    "return": "差し戻し",
    "untouched": "手を付けていない",
    "done": "終了済み",
}

PLANNED: dict[Treatment, lane_deferred.Disposition] = {
    "adopt": "adopted",
    "reject": "rejected",
    "return": "partial",
    "continue": "partial",
}
"""統合の最終化を終えた時の処置。差し戻すWIは、統合したcommitを途中成果として記録する。  pyfltr: allow-comment"""

_FINISHED: dict[str, Treatment] = {WI_STATE_ADOPTED: "adopt", WI_STATE_REJECTED: "reject"}

CHOICES = (
    "終えたWIは`--adopt <WI>`（公開後の確認だけが残るなら、先に`atk wi check-after-release <WI>`で分ける）、"
    "途中成果として続けるWIは`--continue <WI>`、"
    "戻すWIは`--return <WI>`（上流を待つなら`=<上流WI>`）、行わないWIは`--reject <WI>=<理由>`、今回は扱わないWIは`--leave <WI>`"
)


class Row(TypedDict):
    """統合が登録へ記録するWI 1件の扱い。`chosen`は担当が指定した扱いを示し、やり直しの時も引き継ぐ。  pyfltr: allow-comment"""

    name: str
    treatment: Treatment
    chosen: NotRequired[bool]
    commit: NotRequired[str]
    upstream: NotRequired[list[str]]
    note: NotRequired[str]
    answer: NotRequired[object]
    """閉じるUWIの、回答の反映先か保存対象外の理由と、担当が読んだ最後の投稿のID。  pyfltr: allow-comment"""
    commands: NotRequired[list[list[str]]]
    """旧い版が保存した最終化のargv。`lane_integration_legacy`だけが書く。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Facts:
    """扱いを決めるために読む、WI 1件の事実。  pyfltr: allow-comment"""

    state: str | None = WI_STATE_PROCESSING
    """原本が無ければNone。  pyfltr: allow-comment"""
    text: str = ""
    commits: int = 0
    """今回の範囲で`WI:`の行が示すcommitの数。  pyfltr: allow-comment"""
    unlanded: bool = False
    """Gitを変えない統合で、commitが統合先に入っていないか。  pyfltr: allow-comment"""
    landed: bool = False
    """今回の範囲にはなく、統合先に入って未公開のcommitがあるか。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Decision:
    rows: list[Row]
    problems: list[str]
    unlabeled: str | None = None
    """付け忘れの疑い。`--force`で警告にできる。  pyfltr: allow-comment"""


def _automatic(facts: Facts) -> tuple[Treatment, str | None]:
    """指定がない時の扱いと、1つに決まらない時の理由を返す。  pyfltr: allow-comment"""
    if facts.state in _FINISHED:
        return "done", None
    if facts.state is None:
        return "untouched", "原本が見つからない。`atk wi pull`で取得する" if facts.commits else None
    settled = lane_deferred.disposition(facts.state, facts.text, recorded=lambda _heads: True)
    if settled == "observation":
        return "observe", None
    if facts.state != WI_STATE_PROCESSING:
        return "untouched", None
    if not facts.commits:
        if facts.landed and settled is None:
            return "untouched", f"`WI:`の行を持つcommitが既に統合先にあり、終えたかを決められない。{CHOICES}"
        return "untouched", None
    if facts.unlanded:
        return "untouched", f"`WI:`の行を持つcommitが統合先に入っていない。{CHOICES}"
    if settled == "partial":
        return "untouched", f"途中成果の記録があり、残りを終えたかを決められない。{CHOICES}"
    return "adopt", None


def _chosen(row: Row, facts: Facts) -> tuple[Row, str | None]:
    treatment = row["treatment"]
    if (finished := _FINISHED.get(facts.state or "")) is not None:
        problem = None if treatment in {finished, "untouched", "done"} else f"既に{facts.state}で終わっている。指定を外す"
        return {"name": row["name"], "treatment": "done"}, problem
    if treatment in {"untouched", "done"}:
        automatic, problem = _automatic(facts)
        if automatic == "adopt" or (problem is not None and facts.commits):
            return row, f"扱わないWIのcommitが統合の範囲にある。{CHOICES}。外すなら、そのcommitを除いて再レビューする"
        return {**row, "treatment": automatic}, None
    if facts.state is None:
        return row, "原本が見つからない。`atk wi pull`で取得する"
    if treatment == "return" and facts.state != WI_STATE_PROCESSING:
        return row, f"処理中でない（状態 {facts.state}）ため戻せない。指定を外す"
    return row, None


def decide(
    names: Iterable[str], chosen: Mapping[str, Row], facts: Mapping[str, Facts], unlabeled: Sequence[str] = ()
) -> Decision:
    """割当の全件の扱いを決める。`unlabeled`は`WI:`の行が実在するWIを示さないcommit。  pyfltr: allow-comment"""
    rows: list[Row] = []
    problems = [f"{name}: 割当に無いWIには扱いを指定できない" for name in sorted(set(chosen) - set(names))]
    for name in names:
        if name in chosen:
            row, problem = _chosen(chosen[name], facts[name])
        else:
            treatment, problem = _automatic(facts[name])
            row = Row(name=name, treatment=treatment)
        rows.append(row)
        if problem is not None:
            problems.append(f"{name}: {problem}")
    # 終了済み・不採用・観測待ちと、commitを示した採用は、commitがないことを付け忘れの疑いにしない。  pyfltr: allow-comment
    # 担当が扱わないと指定したWIも、付け忘れではないと確かめた結果として除く。  pyfltr: allow-comment
    unlabeled_wis = [
        row["name"]
        for row in rows
        if not facts[row["name"]].commits
        and row["treatment"] in {"adopt", "continue", "return", "untouched"}
        and "commit" not in row
        and not (row.get("chosen") and row["treatment"] == "untouched")
    ]
    suspected = None
    if unlabeled and unlabeled_wis:
        suspected = (
            f"`WI:`の行がないcommit（{'、'.join(oid[:12] for oid in unlabeled)}）と、"
            f"commitのないWI（{'、'.join(unlabeled_wis)}）の両方があり、付け忘れと見分けられない。"
            "commitメッセージに該当する`WI: <ファイル名>`を付け、treeが同じなら再レビューせずに同じ`atk lane submit`を"
            "再実行する。付け忘れでなければ、扱わないWIを`--leave <WI>`で示す"
        )
    return Decision(rows, problems, suspected)


def requested(args: argparse.Namespace) -> dict[str, Row]:
    """`atk lane submit`のオプションから、担当が指定した扱いを読む。  pyfltr: allow-comment"""
    rows: dict[str, Row] = {}
    problems: list[str] = []

    def values(option: str) -> list[tuple[str, str]]:
        pairs = [value.partition("=") for value in getattr(args, option, None) or []]
        return [(name if name.endswith(".md") else f"{name}.md", value.strip()) for name, _, value in pairs]

    treatments: tuple[tuple[str, Treatment], ...] = (
        ("adopt", "adopt"),
        ("reject", "reject"),
        ("return_wi", "return"),
        ("continue_wi", "continue"),
        ("leave", "untouched"),
    )
    for option, treatment in treatments:
        for name, value in values(option):
            if name in rows:
                problems.append(f"{name}: 扱いを2回指定している")
                continue
            row: Row = {"name": name, "treatment": treatment, "chosen": True}
            if value and treatment == "adopt":
                row["commit"] = value
            elif value and treatment == "reject":
                row["note"] = value
            elif value and treatment == "return":
                row["upstream"] = [
                    item if item.endswith(".md") else f"{item}.md" for item in map(str.strip, value.split(",")) if item
                ]
            elif value:
                problems.append(f"{name}: `--continue`と`--leave`はWIのファイル名だけを受け取る")
            rows[name] = row
    notes: dict[str, str] = {}
    for option in ("note", "note_file"):
        for name, value in values(option):
            if name in notes or "note" in rows.get(name, {}):
                problems.append(f"{name}: メモを2回指定している")
                continue
            if option == "note_file":
                try:
                    value = pathlib.Path(value).read_text(encoding="utf-8").strip()
                except (OSError, UnicodeError) as error:
                    problems.append(f"{name}: メモのファイルを読めない: {error}")
                    continue
            notes[name] = value
    for name, note in notes.items():
        if name not in rows or rows[name]["treatment"] not in {"adopt", "reject"}:
            problems.append(f"{name}: メモは`--adopt`か`--reject`で指定したWIにだけ付けられる")
        else:
            rows[name]["note"] = note
    for row in rows.values():
        if row["treatment"] == "reject" and not row.get("note"):
            problems.append(f"{row['name']}: 不採用には理由が要る（`--reject <WI>=<理由>`か`--note-file <WI>=<ファイル>`）")
        elif (note := row.get("note")) and (problem := add_validation.note_placeholder_problem(note)):
            problems.append(f"{row['name']}: {problem}")
    require(problems)
    return rows


def require(problems: Sequence[str]) -> None:
    if problems:
        raise ValueError(
            Check.MISTAKE.explain(
                "WIの扱いを決められない:\n- " + "\n- ".join(problems) + "\n直して同じ`atk lane submit`を再実行する"
            )
        )


def resolve(rows: Mapping[str, Row], tree: pathlib.Path, reviewed: str, target_head: str, *, no_merge: bool) -> None:
    """指定したcommitを完全OIDにし、統合の後に統合先に入ることと、待つWIの実在を確かめる。  pyfltr: allow-comment"""
    problems = []
    for name, row in rows.items():
        if "commit" in row:
            try:
                row["commit"] = lane_records.git(tree, "rev-parse", "--verify", f"{row['commit']}^{{commit}}")
            except ValueError:
                problems.append(f"{name}: commitを解決できない: {row['commit']}")
                continue
            heads = (target_head,) if no_merge else (target_head, reviewed)
            if not any(lane_records.is_ancestor(tree, row["commit"], head) for head in heads):
                problems.append(f"{name}: 統合の後も統合先に入らないcommitでは採用できない: {row['commit']}")
        for upstream in row.get("upstream", ()):
            if upstream == name or lane_integration_steps.local_wi_state(upstream) is None:
                problems.append(f"{name}: 待つWIの原本が見つからない: {upstream}")
    require(problems)


def read_facts(
    names: Sequence[str],
    tree: pathlib.Path,
    initial: str,
    target_head: str,
    reviewed: str,
    published: Sequence[str],
    *,
    no_merge: bool,
) -> tuple[dict[str, Facts], list[str]]:
    """WIごとの事実と、実在するWIを示さないcommitを返す。

    `target_head`から`reviewed`までの未公開のcommitを数える。Gitを変えない統合では、レーンの始点`initial`から数える。
    pyfltr: allow-comment
    """
    base = initial if no_merge else target_head
    published = () if no_merge else published
    traced = lane_deferred.wi_commits(tree, base, reviewed, published)
    notes = locations.private_notes_root()
    wanted = {*names, *traced}
    found = entries.read_named_entries(notes, [(wi, wi) for wi in wanted], target_repo=None)[0] if notes.is_dir() else []
    known = {path.name: (state, text) for path, _, text, state, _ in found}
    # 更新の直後に止まった統合や、ほかのレーンが統合したcommitを、手を付けていないと見なさない。  pyfltr: allow-comment
    landed = {} if no_merge else lane_deferred.wi_commits(tree, initial, base, published)
    facts = {}
    for name in names:
        state, text = known.get(name, (None, ""))
        commits = traced.get(name, set())
        unlanded = no_merge and any(not lane_records.is_ancestor(tree, oid, target_head) for oid in commits)
        facts[name] = Facts(state, text, len(commits), unlanded, bool(landed.get(name)))
    if no_merge:
        return facts, []
    outgoing = lane_records.git(
        tree, "rev-list", "--no-merges", f"{base}..{reviewed}", *(f"^{head}" for head in published)
    ).splitlines()
    labeled = {oid for name, oids in traced.items() if name in known for oid in oids}
    return facts, [oid for oid in outgoing if oid not in labeled]


def commands(row: Row, directory: pathlib.Path, default_note: str) -> list[list[str]]:
    """統合先へ取り込んだ後に、WIの状態を変えるargvを返す。  pyfltr: allow-comment"""
    name, treatment = row["name"], row["treatment"]
    if treatment == "return":
        waits = [argument for wi in row.get("upstream", ()) for argument in ("--add", wi)]
        return [
            *([atk_script("wi", "set-dependencies", name, *waits)] if waits else []),
            atk_script("wi", "return-to-inbox", name),
        ]
    if treatment not in {"adopt", "reject"}:
        return []
    draft = directory / f"note-{name}"
    draft.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.atomic_write(draft, (row.get("note") or default_note) + "\n")
    commit = ("--commit", row["commit"]) if "commit" in row else ()
    answer = ("--answer-dispositions", json.dumps({name: row["answer"]}, ensure_ascii=False)) if "answer" in row else ()
    return [atk_script("wi", treatment, name, "--note-file", str(draft), *commit, *answer)]


def check_answers(rows: Iterable[Row], answers: Mapping[str, object] | None = None) -> None:
    """これから閉じるUWIの回答を担当が読んだかを、最新の本文と照合する。足りなければ投稿と次の操作を示して止める。

    `answers`は`rows`へ書き足し、途中で止まった後の再実行でも使う。
    投稿のIDと判定をツールが補うと、回答を読まずに閉じられるため、渡された値だけを使う。  pyfltr: allow-comment
    """
    rows = list(rows)
    for row in rows:
        if answers and row["name"] in answers:
            row["answer"] = answers[row["name"]]
    closing = [row for row in rows if row["treatment"] in {"adopt", "reject"}]
    notes = locations.private_notes_root()
    paths = {
        row["name"]: path
        for row in closing
        if (path := entries.entry_path(notes, row["name"])).is_file()
        and entries.entry_type_of(path, path.read_text(encoding="utf-8")) == WI_TYPE_UWI
    }
    if extra := sorted(set(answers or {}) - {*paths, *of(rows, {"done"})}):
        require([f"{name}: `--answer-dispositions`は、今回`--adopt`か`--reject`で閉じるUWIにだけ指定する" for name in extra])
    if not paths:
        return
    given = {row["name"]: row["answer"] for row in closing if "answer" in row}
    with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(notes, push_pending=True):
        for action in ("adopt", "reject"):
            targets = [
                paths[row["name"]]
                for row in closing
                if row["treatment"] == action
                and row["name"] in paths
                and entries.entry_state_of(paths[row["name"]]) not in _FINISHED
            ]
            if not targets:
                continue
            values = {path.name: given[path.name] for path in targets if path.name in given}
            transition_preflight.answer_disposition_notes(
                targets,
                action=action,
                actor_is_agent=is_agent_environment(),
                raw=json.dumps(values, ensure_ascii=False) if values else None,
                command=("atk", "lane", "submit"),
            )


def answers_of(raw: str | None) -> dict[str, object]:
    """`--answer-dispositions`のJSONを、UWIの名前ごとの判定として読む。  pyfltr: allow-comment"""
    if raw is None:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        example = json.dumps(
            {"<UWI>": {"artifact": "<反映箇所と判断の1行>", "post": "<読んだ最後の投稿のID>"}}, ensure_ascii=False
        )
        raise ValueError(
            Check.MISTAKE.explain(f"--answer-dispositionsはJSONオブジェクトで指定する。例: {shlex.quote(example)}")
        )
    return value


def same_choice(requested: Row, saved: Row | None) -> bool:
    """担当の指定が、保存した扱いと同じか。commitは保存した完全OIDの短縮でもよい。  pyfltr: allow-comment"""
    if saved is None or not saved.get("chosen"):
        return False
    if (commit := requested.get("commit")) is not None and not saved.get("commit", "").startswith(commit):
        return False
    return ("commit" in requested) == ("commit" in saved) and all(
        requested.get(key) == saved.get(key) for key in ("treatment", "upstream", "note")
    )


def of(rows: Iterable[Row], treatments: Collection[str]) -> list[str]:
    return [row["name"] for row in rows if row["treatment"] in treatments]


def observable(rows: Iterable[Row]) -> list[str]:
    """反映後の観測の記録があれば観測待ちとして扱うWI。統合の後に記録を書いたWIを含む。  pyfltr: allow-comment"""
    return of(rows, {"observe", "untouched", "done"})


def describe(row: Row, facts: Facts) -> str:
    if row.get("chosen"):
        basis = f"指定、`WI:`の行を持つcommit {facts.commits}件"
    elif row["treatment"] == "observe":
        basis = "反映後の観測だけを残す記録"
    else:
        basis = f"`WI:`の行を持つcommit {facts.commits}件"
    detail = "".join(
        f"、{label}: {value}"
        for label, value in (("commit", row.get("commit")), ("待つWI", "・".join(row.get("upstream", ()))))
        if value
    )
    return f"{row['name']}: {LABELS[row['treatment']]}（{basis}、状態 {facts.state or '原本なし'}{detail}）"
