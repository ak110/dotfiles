import collections
import datetime
import itertools
import operator
import pathlib
import re
import typing
import uuid
from collections.abc import Iterator

from agent_toolkit._atk import outcome, wi_save
from agent_toolkit._atk.loop_state import drain, publication_scope, state_file
from agent_toolkit._atk.wi import add, attachments, frontmatter, origins, sync, uwi_thread
from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._atk.wi.add_validation import thread_body
from agent_toolkit._atk.wi.constants import (
    NOTICE_ACTION,
    NOTICE_CHANGE,
    NOTICE_KINDS,
    QUESTION_TYPE_REPORT,
    REPORT_TITLE_PREFIX,
    WI_TYPE_UWI,
    batch_ids,
)
from agent_toolkit._atk.wi.constants import (
    NOTICE_DIRECTORY as DIRECTORY,
)
from agent_toolkit._atk.wi.constants import (
    NOTICE_SOURCE as SOURCE,
)
from agent_toolkit._common.markdown_headings import top_level_atx_headings, without_literal_blocks
from agent_toolkit._common.next_action import for_error

DELIVERY_HOUR = 5
# 画面では見出し2から6が同じ大きさに見えるので、まとまりは見出し1の大きさで、項目の始まりは線で示す。
# pyfltr: allow-comment(判断の理由)
_ITEM_LEVEL = 2
_SEPARATOR = "\n\n---\n\n"


class _Notice(typing.NamedTuple):
    path: pathlib.Path
    at: datetime.datetime
    repo: str
    kind: str
    title: str
    body: str
    roots: tuple[str, ...] = ()
    batch_run_ids: tuple[str, ...] = ()


def held_here() -> bool:
    # 届けるのはprocess-loopなので、止まっているか止まる場所でためると、届ける人がいない。 pyfltr: allow-comment(判断の理由)
    directory = state_file.supervisor_directory()
    return state_file.is_running(directory) and drain.read(directory) is None


def cutoff(now: datetime.datetime) -> datetime.datetime:
    local = now.astimezone()
    today = local.replace(hour=DELIVERY_HOUR, minute=0, second=0, microsecond=0)
    return today if local >= today else today - datetime.timedelta(days=1)


def hold(
    private_notes: pathlib.Path,
    items: list[tuple[str, str]],
    *,
    kind: str,
    now: datetime.datetime,
    batch_run_id: str | None = None,
    origin_awi: list[str] | None = None,
    attachment_changes: attachments.Changes | None = None,
) -> bool:
    with sync.DEFAULT_STORAGE.mutation(private_notes) as mutation:
        # 停止時の最終配信と同じロック内で、準備中に終了待ちに入った場合も即時配信に戻す。 pyfltr: allow-comment(判断の理由)
        if not held_here():
            return False
        written = []
        for repo, body in items:
            path = private_notes / DIRECTORY / f"{now.astimezone():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            content = frontmatter.serialize_frontmatter(
                {
                    **({origins.KEY: origin_awi} if origin_awi else {}),
                    "target_repo": repo,
                    **({"batch_run_ids": [batch_run_id]} if batch_run_id else {}),
                    "notice": kind,
                    "at": now.astimezone().isoformat(),
                },
                f"\n{body.strip()}\n",
            )
            if attachment_changes is None:
                frontmatter.write_entry_text(path, content)
            else:
                with attachment_changes.applied(private_notes, path.name):
                    frontmatter.write_entry_text(path, content)
                written += attachment_changes.relative_paths(private_notes)
            written.append(path.relative_to(private_notes).as_posix())
        mutation.commit(f"chore: hold {len(items)} notices", written)
        return True


def _read(path: pathlib.Path) -> _Notice:
    fields, body = frontmatter.parse_frontmatter(frontmatter.decode_entry_text(path.read_bytes())) or ({}, "")
    uwi_thread.reject_reserved_markup(body, what="お知らせ")
    title, rest = uwi_thread.split_title(body)
    at = datetime.datetime.fromisoformat(str(fields["at"]))
    if at.tzinfo is None or not title or not fields.get("target_repo") or fields.get("notice") not in NOTICE_KINDS:
        raise ValueError("日時、表題、対象リポジトリまたは通知種別が不正")
    title = re.sub(r"^(?:(?:報告|通知)[:：]\s*)+", "", title) or title
    return _Notice(
        path,
        at,
        str(fields["target_repo"]),
        str(fields["notice"]),
        title,
        rest.strip("\n"),
        tuple(origins.names(fields)),
        tuple(batch_ids(fields)),
    )


_DECISION = re.compile(r"^\s*(?:[-*+]\s+)?(?:\*\*|`)?(\d+)(?=[a-z](?![a-zA-Z0-9_]))")
_TOPIC = re.compile(r"^\s*(\d+)(?=[.)]\s)")


def _renumber(lines: list[str], visible: list[str], section: range, numbers: Iterator[int]) -> None:
    labels: dict[str, int] = {}
    for index in section:
        if (match := _DECISION.match(visible[index])) and match[1] not in labels:
            labels[match[1]] = next(numbers)
    for index in section:
        text = visible[index]
        if (match := _TOPIC.match(text) or _DECISION.match(text)) and match[1] in labels:
            lines[index] = text[: match.start(1)] + str(labels[match[1]]) + text[match.end(1) :]


def _lowered(body: str, numbers: Iterator[int]) -> str:
    headings = [
        (token.map[0], level, title)
        for level in range(1, 7)
        for token, title in top_level_atx_headings(body, level)
        if token.map is not None
    ]
    lines = body.split("\n")
    top = min((level for _line, level, _title in headings), default=1)
    if any(title == "自ら確定した判断" for _, _, title in headings):
        visible = without_literal_blocks(body).split("\n")
        for line, level, title in sorted(headings):
            if title == "自ら確定した判断":
                end = min((i for i, h, t in headings if i > line and (h <= level or t == title)), default=len(lines))
                _renumber(lines, visible, range(line + 1, end), numbers)
    for line, level, _title in headings:
        lines[line] = "#" * min(6, level - top + _ITEM_LEVEL + 1) + lines[line].lstrip().lstrip("#")
    return "\n".join(lines)


def _latest_updates(notices: list[_Notice]) -> list[_Notice]:
    updates: dict[tuple[str, str], int] = {}
    result: list[_Notice] = []
    for notice in notices:
        product, _, version = notice.title.rpartition("を")
        if notice.kind != NOTICE_ACTION or not product or not version.endswith("に更新できる"):
            result.append(notice)
            continue
        key = notice.repo, product.casefold()
        if key not in updates:
            updates[key] = len(result)
            result.append(notice)
            continue
        index = updates[key]
        previous = result[index]
        notes = previous.body
        for token, title in top_level_atx_headings(previous.body, 2):
            if title == "更新手順" and token.map is not None:
                notes = "\n".join(previous.body.split("\n")[: token.map[0]]).rstrip()
                break
        result[index] = notice._replace(
            body="\n\n".join(filter(None, (notes, notice.body))),
            roots=tuple(dict.fromkeys(previous.roots + notice.roots)),
        )
    return result


def _compose(notices: list[_Notice], at: datetime.datetime) -> str:
    names = {notice.repo: notice.repo.rsplit("/", 1)[-1] for notice in notices}
    sections: dict[str, list[tuple[str, str]]] = {"行ってほしい操作": []}
    sections.update({name: [] for name in names.values()})
    sections["調べた結果など"] = []
    for notice in _latest_updates(notices):
        name = names[notice.repo]
        if notice.kind == NOTICE_CHANGE:
            section, title = name, notice.title
        else:
            section = "行ってほしい操作" if notice.kind == NOTICE_ACTION else "調べた結果など"
            title = notice.title
            if not re.match(rf"{re.escape(name)}(?![a-z0-9_.-])", title, re.IGNORECASE):
                title = f"{name}: {title}"
        if notice.roots:
            title += "（元のAWI: " + "、".join(notice.roots) + "）"
        sections[section].append((title, notice.body))
    head = f"{REPORT_TITLE_PREFIX}{at.month}月{at.day}日のお知らせ（{'、'.join(dict.fromkeys(names.values()))}）"
    numbers = itertools.count(1)
    parts = [head]
    for section, items in sections.items():
        if items:
            entries = [f"{'#' * _ITEM_LEVEL} {title}\n\n{_lowered(body, numbers)}".strip() for title, body in items]
            parts.append(f"# {section}\n\n" + _SEPARATOR.join(entries))
    return "\n\n".join(parts)


def _with_attachments(
    private_notes: pathlib.Path, notices: list[_Notice]
) -> tuple[list[_Notice], list[tuple[str, bytes]], list[pathlib.Path]]:
    """1件の上限に収まらない添付は、まとめた通知が毎日保存できなくなるより、参照を断り書きに替えて届ける。
    pyfltr: allow-comment(判断の理由)
    """
    room = attachments.SCREEN_LIMITS["item"]
    renamed, added, sources = [], [], []
    for index, notice in enumerate(notices, 1):
        body = notice.body
        for path in attachments.paths(private_notes, notice.path.name):
            data = path.read_bytes()
            reference = re.compile(rf"(?<![A-Za-z0-9_.-])attachment:{re.escape(path.name)}(?![A-Za-z0-9_-]|\.[A-Za-z0-9])")
            if len(data) > room:
                location = path.relative_to(private_notes).as_posix()
                note = f"{path.name}（容量の上限のため省略。private-notes内の`{location}`を開いてください）"
                body, count = reference.subn(note, body)
                if not count:
                    body += f"\n\n{note}"
                continue
            sources.append(path)
            room -= len(data)
            name = f"{index}-{path.name[-100:]}"
            body = reference.sub(f"attachment:{name}", body)
            added.append((name, data))
        renamed.append(notice._replace(body=body))
    return renamed, added, sources


def deliver(private_notes: pathlib.Path, now: datetime.datetime, *, stopping: bool = False) -> str | None:
    """公開を担当する場所が1日届けていない時は、ほかの場所が代わりに届ける。この場所が止まる時は、残りを全部届ける。
    pyfltr: allow-comment(判断の理由)
    """
    at = now.astimezone() if stopping else cutoff(now)
    missed = at - datetime.timedelta(days=1)
    with sync.DEFAULT_STORAGE.mutation(private_notes) as mutation:
        notices = []
        for path in (private_notes / DIRECTORY).glob("*.md"):
            try:
                notice = _read(path)
            except (OSError, ValueError, KeyError) as error:
                outcome.report_warning(
                    f"お知らせの配信から除外した: {path} ({error})",
                    next_action=for_error(error, hint="ファイルの形式と読取権限を確認してください"),
                )
                continue
            if notice.at < at:
                notices.append(notice)
        notices.sort(key=operator.attrgetter("at"))
        takes_over = stopping or publication_scope.publishing_place() or any(notice.at < missed for notice in notices)
        if not takes_over:
            return None
        # 区切りの時刻をファイル名に使い、遅れて同期された通知で同じ日に2件目を届けない。 pyfltr: allow-comment(判断の理由)
        folder = wi_entries.entry_path(private_notes, f"{at:%Y%m%d-%H%M%S}-000.md").parent
        if not notices:
            return None
        for path in folder.glob(f"{at:%Y%m%d-%H%M%S}-*.md"):
            data, _ = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) or ({}, "")
            if data.get("type") == WI_TYPE_UWI and data.get("source") == SOURCE:
                return None
        composed, added, sources = _with_attachments(private_notes, notices)
        changes = attachments.Changes(added=added, reports=False) if added else None
        roots = list(dict.fromkeys(root for notice in notices for root in notice.roots))
        metadata: dict[str, object] = {origins.KEY: roots} if roots else {}
        if runs := list(dict.fromkeys(run for notice in notices for run in notice.batch_run_ids)):
            metadata["batch_run_ids"] = runs
        ((filename, _content),) = add.add_entries_locked(
            private_notes,
            parsed_messages=[
                (
                    metadata,
                    thread_body(
                        _compose(composed, at), {}, question_type=QUESTION_TYPE_REPORT, choices=None, source=SOURCE, now=now
                    ),
                )
            ],
            target_repo=collections.Counter(notice.repo for notice in notices).most_common(1)[0][0],
            source=SOURCE,
            now=at,
            entry_type=WI_TYPE_UWI,
            scope=None,
            question_type=QUESTION_TYPE_REPORT,
            choices=None,
            attachment_changes=changes,
        )
        removed = [*(notice.path for notice in notices), *sources]
        for path in removed:
            wi_save.remove(path)
        written = [wi_entries.entry_path(private_notes, filename), *removed, *(changes.paths if changes else ())]
        mutation.commit(
            f"chore: deliver {len(notices)} notices", [path.relative_to(private_notes).as_posix() for path in written]
        )
        return filename
