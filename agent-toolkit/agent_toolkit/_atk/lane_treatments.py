"""1つに決まらない時は、推測で採用せずに止める。 pyfltr: allow-comment(判断の理由)"""

from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib
import shlex
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Literal, NotRequired, TypedDict

from agent_toolkit._atk import lane_integration_steps, lane_records, lane_settlement
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.run_command import atk_script
from agent_toolkit._atk.wi import entries, sync
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_PROCESSING, WI_STATE_REJECTED, WI_TYPE_UWI
from agent_toolkit._atk.wi.mutations import transition_preflight
from agent_toolkit._common import atomic_file
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._plan import locations

type Treatment = Literal["adopt", "continue", "reject", "return", "untouched", "done", "automatic"]
"""`automatic`は、メモだけを渡されたWIの指定で、扱いを決めた後の行には残らない。 pyfltr: allow-comment(判断の理由)"""

LABELS: dict[Treatment, str] = {
    "adopt": "採用",
    "continue": "続ける",
    "reject": "不採用",
    "return": "差し戻し",
    "untouched": "手を付けていない",
    "done": "終了済み",
    "automatic": "コミットと状態から決める",
}

PLANNED: dict[Treatment, lane_settlement.Disposition] = {
    "adopt": "adopted",
    "reject": "rejected",
    "return": "partial",
    "continue": "partial",
}

_FINISHED: dict[str, Treatment] = {WI_STATE_ADOPTED: "adopt", WI_STATE_REJECTED: "reject"}

CHOICES = (
    "終えたWIは`--adopt <WI>`（公開後の確認だけが残るなら、先に`atk wi check-after-release <WI>`で分ける）、"
    "このレーンで続けるWIは未着手でも`--continue <WI>`、"
    "戻すWIは`--return <WI>`（上流を待つなら`=<上流WI>`）、行わないWIは`--reject <WI>=<理由>`、手放して`inbox`へ戻すWIは`--leave <WI>`"
)


class Row(TypedDict):
    name: str
    treatment: Treatment
    chosen: NotRequired[bool]
    commit: NotRequired[str]
    upstream: NotRequired[list[str]]
    note: NotRequired[str]
    answer: NotRequired[object]
    commands: NotRequired[list[list[str]]]


@dataclasses.dataclass(frozen=True)
class Facts:
    state: str | None = WI_STATE_PROCESSING
    text: str = ""
    commits: int = 0
    unlanded: bool = False
    landed: bool = False


@dataclasses.dataclass(frozen=True)
class Decision:
    rows: list[Row]
    problems: list[str]
    unlabeled: str | None = None


def _automatic(facts: Facts) -> tuple[Treatment, str | None]:
    if facts.state in _FINISHED:
        return "done", None
    if facts.state is None:
        return "untouched", "WIのファイルが見つからない。`atk wi pull`で取得する" if facts.commits else None
    settled = lane_settlement.disposition(facts.state, facts.text, recorded=lambda _heads: True)
    if facts.state != WI_STATE_PROCESSING:
        return "untouched", None
    if not facts.commits:
        if facts.landed and settled is None:
            return "untouched", f"`WI:`の行を持つコミットが既に統合先にあり、終えたかを決められない。{CHOICES}"
        return "untouched", None
    if facts.unlanded:
        return "untouched", f"`WI:`の行を持つコミットが統合先に入っていない。{CHOICES}"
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
            return row, f"扱わないWIのコミットが取り込みの範囲にある。{CHOICES}。外すなら、そのコミットを除いて再レビューする"
        return {**row, "treatment": automatic}, None
    if facts.state is None:
        return row, "WIのファイルが見つからない。`atk wi pull`で取得する"
    if treatment == "return" and facts.state != WI_STATE_PROCESSING:
        return row, f"処理中でない（状態 {facts.state}）ため戻せない。指定を外す"
    return row, None


def decide(
    names: Iterable[str],
    chosen: Mapping[str, Row],
    facts: Mapping[str, Facts],
    unlabeled: Sequence[str] = (),
    leaving: Collection[str] = (),
) -> Decision:
    rows: list[Row] = []
    problems = [
        f"{name}: 割当に無いWIか、このレーンで処置を終えたWIには扱いを指定できない" for name in sorted(set(chosen) - set(names))
    ]
    for name in names:
        given = chosen.get(name)
        if given is not None and given["treatment"] != "automatic":
            row, problem = _chosen(given, facts[name])
        else:
            treatment, problem = _automatic(facts[name])
            row = Row(name=name, treatment=treatment)
            if given is not None and treatment == "adopt":
                row["note"] = given["note"]
            elif given is not None and treatment != "done" and problem is None:
                problem = f"メモは採用か不採用にするWIにだけ付けられる。扱いは「{LABELS[treatment]}」に決まった。{CHOICES}"
        rows.append(row)
        if problem is not None:
            problems.append(f"{name}: {problem}")
    unlabeled_wis = [
        row["name"]
        for row in rows
        if row["name"] not in leaving
        and not facts[row["name"]].commits
        and row["treatment"] in {"adopt", "continue", "return", "untouched"}
        and "commit" not in row
        and not (row.get("chosen") and row["treatment"] in {"continue", "untouched"})
    ]
    suspected = None
    if unlabeled and unlabeled_wis:
        kept = [name for name in unlabeled_wis if name in chosen and chosen[name]["treatment"] != "automatic"]
        ways = []
        if len(kept) < len(unlabeled_wis):
            ways.append("このレーンで続けるなら`--continue <WI>`、手放して`inbox`へ戻すなら`--leave <WI>`を足す")
        if kept:
            ways.append(
                f"扱いを指定したWI（{'、'.join(kept)}）は、"
                "指定を変えずに`--force --reason <付け忘れでないと確かめた根拠>`を足す"
            )
        suspected = (
            f"`WI:`の行がないコミット（{'、'.join(oid[:12] for oid in unlabeled)}）と、"
            f"コミットのないWI（{'、'.join(unlabeled_wis)}）の両方があり、付け忘れと見分けられない。"
            "該当するコミットへ`WI: <ファイル名>`の行を付ける（ツリーが同じなら再レビューは要らない）。"
            f"付けないWIは、{'。'.join(ways)}"
        )
    return Decision(rows, problems, suspected)


_NOTE_TARGET = "メモは採用か不採用にするWIにだけ付けられる。`--continue`・`--return`・`--leave`のWIからはメモを外す"


def carried(rows: Iterable[Row]) -> dict[str, Row]:
    """止まった取り込みで渡された指定とメモを、次の実行へ引き継ぐ形で返す。 pyfltr: allow-comment(判断の理由)"""
    return {
        row["name"]: row if row.get("chosen") else {"name": row["name"], "treatment": "automatic", "note": row["note"]}
        for row in rows
        if row.get("chosen") or "note" in row
    }


def is_finished(facts: Facts) -> bool:
    return facts.state in _FINISHED


def applies(row: Row, facts: Facts) -> bool:
    """止まっている間に終わったか戻ったWIの指定は、引き継ぐと、担当が外せない指定で断り続ける。
    pyfltr: allow-comment(判断の理由)
    """
    if (finished := _FINISHED.get(facts.state or "")) is not None:
        return row["treatment"] == finished
    return row["treatment"] != "return" or facts.state == WI_STATE_PROCESSING


def combined(saved: Mapping[str, Row], given: Mapping[str, Row]) -> dict[str, Row]:
    """メモだけの指定で、前に指定した扱いを消さない。 pyfltr: allow-comment(判断の理由)"""
    result = dict(saved)
    problems = []
    for name, row in given.items():
        previous = saved.get(name)
        if row["treatment"] != "automatic" or previous is None or not previous.get("chosen"):
            result[name] = row
        elif previous["treatment"] in {"adopt", "reject"}:
            result[name] = {**previous, "note": row["note"]}
        else:
            problems.append(f"{name}: 前の実行で「{LABELS[previous['treatment']]}」と指定している。{_NOTE_TARGET}")
    require(problems)
    return result


def requested(args: argparse.Namespace) -> dict[str, Row]:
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
        if name not in rows:
            rows[name] = {"name": name, "treatment": "automatic", "note": note}
        elif rows[name]["treatment"] not in {"adopt", "reject"}:
            problems.append(f"{name}: {_NOTE_TARGET}")
        else:
            rows[name]["note"] = note
    for row in rows.values():
        if row["treatment"] == "reject" and not row.get("note"):
            problems.append(f"{row['name']}: 不採用には理由が要る（`--reject <WI>=<理由>`か`--note-file <WI>=<ファイル>`）")
    require(problems)
    return rows


def require(problems: Sequence[str]) -> None:
    if problems:
        raise ActionableError(
            Check.MISTAKE.explain("WIの扱いを決められない:\n- " + "\n- ".join(problems)),
            next_action="上の項目の対処をすべて終えてから、同じ`atk lane submit`を再実行する",
        )


def resolve(rows: Mapping[str, Row], tree: pathlib.Path, reviewed: str, target_head: str, *, no_merge: bool) -> None:
    problems = []
    for name, row in rows.items():
        if "commit" in row:
            try:
                row["commit"] = lane_records.git(tree, "rev-parse", "--verify", f"{row['commit']}^{{commit}}")
            except ValueError:
                problems.append(f"{name}: コミットを解決できない: {row['commit']}")
                continue
            heads = (target_head,) if no_merge else (target_head, reviewed)
            if not any(lane_records.is_ancestor(tree, row["commit"], head) for head in heads):
                problems.append(f"{name}: 取り込みの後も統合先に入らないコミットでは採用できない: {row['commit']}")
        for upstream in row.get("upstream", ()):
            if upstream == name or lane_integration_steps.local_wi_state(upstream) is None:
                problems.append(f"{name}: 待つWIのファイルが見つからない: {upstream}")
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
    base = initial if no_merge else target_head
    published = () if no_merge else published
    traced = lane_settlement.wi_commits(tree, base, reviewed, published)
    notes = locations.private_notes_root()
    wanted = {*names, *traced}
    found = entries.read_named_entries(notes, [(wi, wi) for wi in wanted], target_repo=None)[0] if notes.is_dir() else []
    known = {path.name: (state, text) for path, _, text, state, _ in found}
    # 更新の直後に止まった取り込みや、ほかのレーンが取り込んだコミットを、手を付けていないと見なさない。
    # pyfltr: allow-comment(判断の理由)
    landed = {} if no_merge else lane_settlement.wi_commits(tree, initial, base, published)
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


def commands(row: Row, directory: pathlib.Path, default_note: str, lane: str) -> list[list[str]]:
    """採用か不採用のメモの末尾に、レーンの識別子を残す。
    `agent-toolkit/skills/atk-mode/scripts/wi_stage_costs_records.py`の`lanes_of`が、消費をレーンへ付けるために読む。
    pyfltr: allow-comment(連動先)
    """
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
    atomic_file.atomic_write(draft, f"{row.get('note') or default_note}\nレーン: {lane}\n")
    commit = ("--commit", row["commit"]) if "commit" in row else ()
    answer = ("--answer-dispositions", json.dumps({name: row["answer"]}, ensure_ascii=False)) if "answer" in row else ()
    return [atk_script("wi", treatment, name, "--note-file", str(draft), *commit, *answer)]


def check_answers(rows: Iterable[Row], answers: Mapping[str, object] | None = None) -> None:
    """投稿のIDと判定をツールが補うと、回答を読まずに閉じられるため、渡された値だけを使う。
    pyfltr: allow-comment(判断の理由)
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
    if saved is None:
        return False
    if requested["treatment"] == "automatic":
        return saved["treatment"] in {"adopt", "reject"} and saved.get("note") == requested["note"]
    if not saved.get("chosen"):
        return False
    if (commit := requested.get("commit")) is not None and not saved.get("commit", "").startswith(commit):
        return False
    return ("commit" in requested) == ("commit" in saved) and all(
        requested.get(key) == saved.get(key) for key in ("treatment", "upstream", "note")
    )


def of(rows: Iterable[Row], treatments: Collection[str]) -> list[str]:
    return [row["name"] for row in rows if row["treatment"] in treatments]


def describe(rows: Iterable[Row], facts: Mapping[str, Facts] | None = None, *, commits: bool = False) -> list[str]:
    lines = []
    done = []
    for row in rows:
        name = row["name"]
        if row["treatment"] == "done":
            done.append(name)
        elif facts is not None:
            lines.append(_describe(row, facts[name]))
        else:
            detail = f"（コミット {row['commit']}）" if commits and "commit" in row else ""
            lines.append(f"{name}: {LABELS[row['treatment']]}{detail}")
    if done:
        lines.append(f"{LABELS['done']}: {'、'.join(done)}")
    return lines


def _describe(row: Row, facts: Facts) -> str:
    if row.get("chosen"):
        basis = f"指定、`WI:`の行を持つコミット{facts.commits}件"
    else:
        basis = f"`WI:`の行を持つコミット{facts.commits}件"
    detail = "".join(
        f"、{label}: {value}"
        for label, value in (("commit", row.get("commit")), ("待つWI", "・".join(row.get("upstream", ()))))
        if value
    )
    return f"{row['name']}: {LABELS[row['treatment']]}（{basis}、状態 {facts.state or 'ファイルなし'}{detail}）"
