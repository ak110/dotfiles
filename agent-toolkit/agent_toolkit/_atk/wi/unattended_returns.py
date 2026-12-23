"""処理中から戻った後に、次の一手も待ちも記録されていない未割当のAWIを探して知らせる。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import subprocess
from collections.abc import Collection, Iterable

from agent_toolkit._atk import outcome
from agent_toolkit._atk.wi.constants import WI_STATE_INBOX, WI_STATE_PROCESSING, WI_TYPE_AWI
from agent_toolkit._atk.wi.frontmatter import has_merge_branch
from agent_toolkit._atk.wi.sections import h2_sections
from agent_toolkit._common.frontmatter import parse_frontmatter
from agent_toolkit._git import command as git_command
lazy from agent_toolkit._atk.wi import listing_candidates

NEXT_STEP_LABEL = "次の一手:"
_NEXT_STEP_PARTS = ("判定:", "担当:", "契機:")
_WAIT_KEYS = ("depends_on", "cooldown_until", "cooldown_recheck")
_RESULT_HEADING = "処理結果"
_TRANSITION_SUBJECT = "^chore: (return|release|start processing) "


def _next_steps(text: str) -> set[str]:
    lines = h2_sections(text).get(_RESULT_HEADING, "").splitlines()
    steps = {line.strip().removeprefix("- ").removeprefix("* ").strip() for line in lines}
    return {line for line in steps if line.startswith(NEXT_STEP_LABEL) and all(part in line for part in _NEXT_STEP_PARTS)}


def _metadata(text: str) -> dict[str, object]:
    parsed = parse_frontmatter(text)
    return parsed[0] if parsed is not None else {}


def _waits(text: str) -> dict[str, object]:
    meta = _metadata(text)
    return {key: meta.get(key) for key in _WAIT_KEYS if meta.get(key)}


def _returned(private_notes: pathlib.Path, commit: str, subject: str, relative: str) -> bool:
    """差し戻しか所有の解放のcommitで、処理中からinboxへ移ったか。

    差し戻しの件名は終了済みの項目の再オープンと共通で、解放の件名は所有を更新しただけの項目も含むため、前後の状態で見分ける。
    pyfltr: allow-comment
    """
    if not subject.startswith(("chore: return ", "chore: release ")):
        return False
    after = _metadata(_show(private_notes, commit, relative)).get("state")
    return (
        after == WI_STATE_INBOX and _metadata(_show(private_notes, f"{commit}^", relative)).get("state") == WI_STATE_PROCESSING
    )


def _show(private_notes: pathlib.Path, commit: str, relative: str) -> str:
    result = git_command.run(
        ["show", f"{commit}:{relative}"],
        cwd=private_notes,
        capture_output=True,
        text=True,
        timeout=10.0,
        recover_stale_lock=False,
    )
    return result.stdout if result.returncode == 0 else ""


def find(private_notes: pathlib.Path, entries: list[tuple[pathlib.Path, str]]) -> list[str]:
    """処理中から戻った後に、次の一手も外部の待ちも残っていないAWIの名前を返す。

    戻りは差し戻し（`return-to-inbox`）と所有者の終了による着手の解放の両方で、private-notesの遷移のcommitから読む。
    本文の経緯の節は添付へ移りうるため使わず、最後の着手の時点の本文と比べて、
    `## 処理結果`の`次の一手:`の行と待ちの手段（依存・冷却期限・再確認）のどちらかが増えたかで確かめる。
    pyfltr: allow-comment
    """
    if not entries or not (private_notes / ".git").exists():  # Git管理でなければ遷移の履歴がない。  # pyfltr: allow-comment
        return []
    relative = {path.name: path.relative_to(private_notes).as_posix() for path, _text in entries}
    # 候補のパスで絞ると、履歴の全commitの差分を調べて20秒を超えるため、件名で絞る。  # pyfltr: allow-comment
    result = git_command.run(
        ["log", "--format=%x1e%H%x00%s", "--name-only", "-z", "-E", f"--grep={_TRANSITION_SUBJECT}", "HEAD"],
        cwd=private_notes,
        capture_output=True,
        text=True,
        timeout=20.0,
        recover_stale_lock=False,
    )
    if result.returncode:
        raise ValueError(f"private-notesの遷移の履歴を読めない: {result.stderr.strip()}")
    events: dict[str, list[tuple[str, str]]] = {}
    for block in result.stdout.split("\x1e")[1:]:
        header, _, files = block.partition("\n")
        commit, _, subject = header.strip("\0").partition("\0")
        for raw in files.strip("\n\0").split("\0"):
            name = pathlib.PurePosixPath(raw).name
            if name in relative:
                events.setdefault(name, []).append((commit, subject))
    found: list[str] = []
    for path, text in entries:
        name = path.name
        returned = False
        started: str | None = None
        for commit, subject in events.get(name, []):
            if not returned:
                returned = _returned(private_notes, commit, subject, relative[name])
            elif subject.startswith("chore: start processing "):
                started = commit
                break
        if not returned:
            continue
        before = _show(private_notes, started, relative[name]) if started else ""
        if _next_steps(text) - _next_steps(before):
            continue
        waits = _waits(text)
        if waits and waits != _waits(before):
            continue
        found.append(name)
    return sorted(found)


def warn(snapshots: Iterable[listing_candidates.RepositorySnapshot], assigned: Collection[str]) -> None:
    """今着手できて、どのレーンにも割り当てていないAWIについて警告する。  pyfltr: allow-comment"""
    entries: dict[pathlib.Path, list[tuple[pathlib.Path, str]]] = {}
    for snapshot in snapshots:
        for path, _repo, text, state, kind in snapshot.candidates:
            if (
                state == WI_STATE_INBOX
                and kind == WI_TYPE_AWI
                and path.name in snapshot.readiness.ready
                and path.name not in assigned
                and not has_merge_branch(_metadata(text))
            ):
                entries.setdefault(snapshot.private_notes, []).append((path, text))
    try:
        unattended = [name for notes, rows in entries.items() for name in find(notes, rows)]
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        outcome.report_warning(
            f"処理中から戻ったWIの次の一手を照合できない: {error}",
            next_action="private-notesの履歴を確認してから、戻ったWIの次の一手と待ちを照合する",
        )
        return
    if unattended:
        outcome.report_warning(
            f"処理中から戻った後に次の一手も待ちもない未割当WIがある: {'、'.join(unattended)}",
            next_action=(
                f"既存の報告と判断から、失敗した案と異なる次の一手（なければ切り分け）を決め、`## 処理結果`へ"
                f"「{NEXT_STEP_LABEL} …。判定: …。担当: …。契機: …」の1行で記録する。今できるなら割り当てる"
            ),
            source="unattended-returns",
        )
