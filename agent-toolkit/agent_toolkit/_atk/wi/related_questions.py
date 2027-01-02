from __future__ import annotations

import subprocess
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

from agent_toolkit._atk import outcome
from agent_toolkit._atk.wi import archive, entry_index, origins, sections, sync, uwi_scan
from agent_toolkit._atk.wi.constants import (
    QUESTION_TYPE_POST_APPROVAL,
    QUESTION_TYPE_REPORT,
    WI_STATE_ADOPTED,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
    WI_TYPE_UWI,
)
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import wi_archive
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.rejection import Check

_FETCH_TIMEOUT_SECONDS = 15.0
_CONTINUE = "`agent-toolkit:draft-wi/references/draft-uwi.md`「構成」の「スレッドでの往復」"
_REPLY_SOURCE = "user-reply"
_STATES = {WI_STATE_PROCESSING: "処理中", WI_STATE_ADOPTED: "終了済み", WI_STATE_REJECTED: "終了済み"}


class _Related(NamedTuple):
    name: str
    title: str
    status: str
    continues: bool

    def line(self) -> str:
        return f"{self.name}{f'（{self.status}）' if self.status else ''} {self.title}".rstrip()


def _related(name: str, state: str | None, metadata: Mapping[str, object], text: str) -> _Related:
    kind = metadata.get("question_type")
    replied = metadata.get("source") == _REPLY_SOURCE
    continues = replied if kind == QUESTION_TYPE_REPORT and uwi_scan.is_report(text) else kind != QUESTION_TYPE_POST_APPROVAL
    statuses = [_STATES[state]] if state in _STATES else []
    if continues and not uwi_scan.is_report(text) and state not in (WI_STATE_ADOPTED, WI_STATE_REJECTED):
        statuses.append("回答あり・処理前" if uwi_scan.is_uwi_answered(text) else "未回答")
    return _Related(name, sections.title(text), "、".join(statuses), continues)


def _find(notes: Path, requested: set[str]) -> list[_Related]:
    """元のAWIを作らせた質問UWIは、複数の話題を束ねることがあるため、続ける先にせず知らせるだけにする。
    pyfltr: allow-comment(判断の理由)
    """
    rows = entry_index.EntryIndex.scan_cli(notes).rows
    records = wi_archive.records(notes)
    metadata = {name: record.metadata for name, record in records.items()} | {row.path.name: row.metadata for row in rows}
    starts = {
        parent
        for name in requested & metadata.keys()
        for parent in origins.parents(metadata[name])
        if metadata.get(parent, {}).get("type") == WI_TYPE_UWI
    }
    wanted = {
        name
        for name, data in metadata.items()
        if data.get("type") == WI_TYPE_UWI and (name in starts or not requested.isdisjoint(origins.names(data)))
    }
    found = {
        row.path.name: _related(row.path.name, row.state, row.metadata, row.text) for row in rows if row.path.name in wanted
    }
    archived = {name: records[name] for name in wanted - found.keys()}
    try:
        texts = archive.bodies(notes, archived, local_only=True) if archived else {}
    except ActionableError:
        texts = {}
    for name, record in archived.items():
        found[name] = _related(name, WI_STATE_ADOPTED, record.metadata, texts.get(name, ""))
    return [item._replace(continues=item.continues and name not in starts) for name, item in sorted(found.items())]


def refresh(notes: Path) -> None:
    """登録は手元に保存してから裏で同期するため、別のホストの質問は、確かめる前に取り込む。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        with sync.local_save(False), sync.repo_lock(notes):
            sync.pull_remote(notes, fetch_timeout=_FETCH_TIMEOUT_SECONDS)
    except (OSError, RuntimeError, ActionableError, subprocess.SubprocessError) as error:
        outcome.report_warning(
            f"ほかのホストの最新の質問を取り込めなかったため、手元にある質問だけで重複を確かめる: {error}",
            next_action=for_error(
                error, hint="登録は続く。同期が戻ったら`atk wi list --type=uwi --pull`で同じ問いがないかを見る"
            ),
            source="wi-related-question",
        )


def check(notes: Path, messages: Iterable[tuple[dict[str, object], str]], *, distinct_from: Collection[str] = ()) -> None:
    requested = {name for data, _ in messages for name in origins.names(data)}
    if not requested:
        return
    related = _find(notes, requested)
    if continued := [item for item in related if item.continues and item.name not in distinct_from]:
        flags = " ".join(f"--distinct-from {item.name}" for item in continued)
        raise WebInputError(
            Check.MISTAKE.explain(
                "同じ元のAWIについて、質問を続けられるUWIがある:\n" + "\n".join(f"  {item.line()}" for item in continued)
            ),
            next_action=(
                "`atk wi show <UWI>`で内容を読み、答えが出ていれば登録せずにそれを使う。"
                f"残る質問は、{_CONTINUE}に従い、元のUWIで`atk wi reply <UWI> --question-file <JSON>`を使って尋ねる"
                "（終了済みなら再開し、別の担当が処理中なら終わるのを待つ）。"
                f"話題が別の時と、前の質問の答えを待つと作業が止まる時だけ、`{flags}`を付けて登録する"
            ),
        )
    if others := [item for item in related if not item.continues]:
        outcome.report_warning(
            "同じ依頼について、前に届けたものがある:\n" + "\n".join(f"  {item.line()}" for item in others),
            next_action="答えが出ていないかを`atk wi show <UWI>`で確かめ、出ていれば今回登録したUWIを`atk wi rm`で消す",
            source="wi-related-question",
        )
