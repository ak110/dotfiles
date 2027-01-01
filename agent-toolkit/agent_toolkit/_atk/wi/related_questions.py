from __future__ import annotations

import subprocess
from collections.abc import Collection, Iterable
from pathlib import Path
from typing import NamedTuple

from agent_toolkit._atk import outcome
from agent_toolkit._atk.wi import archive, entry_index, formatters, origins, sync, uwi_scan
from agent_toolkit._atk.wi.constants import (
    QUESTION_TYPE_POST_APPROVAL,
    WI_ACTIVE_STATES,
    WI_TYPE_UWI,
)
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import wi_archive
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.rejection import Check

_FETCH_TIMEOUT_SECONDS = 15.0
_CONTINUE = "`agent-toolkit:draft-wi/references/draft-uwi.md`「構成」の「スレッドでの往復」"


class _Related(NamedTuple):
    name: str
    title: str
    pending: bool
    answered: bool

    def line(self) -> str:
        status = f"（{'回答あり・処理前' if self.answered else '未回答'}）" if self.pending else ""
        return f"{self.name}{status} {self.title}".rstrip()


def _title(text: str) -> str:
    return formatters.body_summary(text).lstrip("#").strip()


def _find(notes: Path, requested: set[str]) -> list[_Related]:
    found: dict[str, _Related] = {}
    for entry in entry_index.EntryIndex.scan_cli(notes).rows:
        if entry.kind != WI_TYPE_UWI or requested.isdisjoint(origins.names(entry.metadata)):
            continue
        pending = (
            entry.state in WI_ACTIVE_STATES
            and entry.metadata.get("question_type") != QUESTION_TYPE_POST_APPROVAL
            and not uwi_scan.is_report(entry.text)
        )
        found[entry.path.name] = _Related(entry.path.name, _title(entry.text), pending, uwi_scan.is_uwi_answered(entry.text))
    archived = {
        name: record
        for name, record in wi_archive.records(notes).items()
        if name not in found
        and record.metadata.get("type") == WI_TYPE_UWI
        and not requested.isdisjoint(origins.names(record.metadata))
    }
    try:
        texts = archive.bodies(notes, archived, local_only=True) if archived else {}
    except ActionableError:
        texts = {}
    for name in archived:
        found[name] = _Related(name, _title(texts.get(name, "")), False, False)
    return [found[name] for name in sorted(found)]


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
    if pending := [item for item in related if item.pending and item.name not in distinct_from]:
        flags = " ".join(f"--distinct-from {item.name}" for item in pending)
        raise WebInputError(
            Check.MISTAKE.explain(
                "同じ元のAWIについて、まだ終了していない質問がある:\n" + "\n".join(f"  {item.line()}" for item in pending)
            ),
            next_action=(
                "`atk wi show <UWI>`で内容を読み、同じ判断なら登録せず、その回答を待つか使う"
                f"（続きは{_CONTINUE}に従って元のUWIで尋ねる）。別の判断だと確かめたら`{flags}`を付けて登録する"
            ),
        )
    if past := [item for item in related if not item.pending]:
        outcome.report_warning(
            "同じ元のAWIについて、前に届けた質問か報告がある:\n" + "\n".join(f"  {item.line()}" for item in past),
            next_action=(
                f"同じ話題なら、今回登録したUWIを`atk wi rm`で消し、{_CONTINUE}に従って元のUWIで続ける。"
                "別の話題なら、することはない"
            ),
            source="wi-related-question",
        )
