from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import re
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import entry_index, user_comment, waits
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi import sync as wi_sync
from agent_toolkit._atk.wi.mutations import entry_edit
from agent_toolkit._common import display_time
from agent_toolkit._common.atomic_file import atomic_write

MINIMUM_AGE = datetime.timedelta(days=1)
"""対象のリポジトリの多くは、公開から1日たったバージョンだけを依存の解決に使う。 pyfltr: allow-comment(外部制約)"""
FAILURE_REPORT_COUNT = 2
_FAILURES = "upstream-read-failures.json"
_STABLE = re.compile(r"[0-9]+(?:\.[0-9]+)*(?:\.post[0-9]+)?")
_TIMEOUT = (5, 60)


class ReadError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class Release:
    version: str
    published: datetime.datetime


type Read = Callable[[str, datetime.datetime], Release | None]


def order(version: str) -> tuple[tuple[int, ...], int]:
    numbers, _, post = version.partition(".post")
    parts = [int(part) for part in numbers.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts), int(post) if post else -1


def _published(package: str, payload: Mapping[str, Any]) -> dict[str, datetime.datetime | None]:
    if package.startswith("npm:"):
        times = payload["time"]
        return {
            version: display_time.parse_aware(times.get(version))
            for version, item in payload["versions"].items()
            if not item.get("deprecated")
        }
    return {
        version: min(
            (at for file in files if not file.get("yanked") and (at := display_time.parse_aware(file["upload_time_iso_8601"]))),
            default=None,
        )
        for version, files in payload["releases"].items()
    }


def newest(package: str, payload: Mapping[str, Any], now: datetime.datetime) -> Release | None:
    try:
        published = _published(package, payload)
    except (KeyError, TypeError, AttributeError) as error:
        raise ReadError(f"{package}の応答の形が想定と違う: {type(error).__name__}: {error}") from error
    settled = [
        Release(version, at)
        for version, at in published.items()
        if at is not None and now - at >= MINIMUM_AGE and _STABLE.fullmatch(version)
    ]
    return max(settled, key=lambda item: order(item.version), default=None)


def read(package: str, now: datetime.datetime) -> Release | None:
    import requests  # noqa: PLC0415  # 点検の時だけ使う

    registry, _, name = package.partition(":")
    quoted = urllib.parse.quote(name, safe="@")
    url = f"https://registry.npmjs.org/{quoted}" if registry == "npm" else f"https://pypi.org/pypi/{quoted}/json"
    try:
        response = requests.get(url, timeout=_TIMEOUT)
        response.raise_for_status()
        payload = response.json()
    except (OSError, ValueError) as error:
        raise ReadError(f"{package}のバージョンを読めない: {type(error).__name__}: {error}") from error
    return newest(package, payload, now)


def _read_all(
    packages: Iterable[str], now: datetime.datetime, read_release: Read
) -> tuple[dict[str, Release | None], dict[str, str]]:
    found: dict[str, Release | None] = {}
    failed: dict[str, str] = {}
    for package in sorted(set(packages)):
        try:
            found[package] = read_release(package, now)
        except ReadError as error:
            failed[package] = str(error)
    return found, failed


def _repeated_failures(directory: pathlib.Path, failed: Mapping[str, str]) -> list[str]:
    path = directory / _FAILURES
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
        counts = {package: int(previous.get(package, 0)) + 1 for package in failed}
    except OSError, ValueError, TypeError, AttributeError:
        counts = dict.fromkeys(failed, 1)
    if failed or path.exists():
        atomic_write(path, json.dumps(counts, ensure_ascii=False))
    return [f"{failed[package]}（{count}回続けて）" for package, count in counts.items() if count >= FAILURE_REPORT_COUNT]


def _section(name: str, waited: tuple[str, ...], found: Mapping[str, Release | None], now: datetime.datetime) -> str | None:
    rows, checked, changed = [], [], False
    for value in waited:
        package, version = waits.split_release(value)
        release = found.get(package)
        if release is not None and order(release.version) > order(version):
            changed = True
            published = display_time.format_display_time(release.published.timestamp(), unknown="不明")
            rows.append(f"- {package}: {version} → {release.version}（公開 {published}）")
            checked.append(f"{package}@{release.version}")
        else:
            rows.append(
                f"- {package}: {version}のまま" if package in found else f"- {package}: {version}（今回は読めなかった）"
            )
            checked.append(value)
    if not changed:
        return None
    options = " ".join(f"--wait-release '{value}'" for value in checked)
    return (
        f"## 追記: 上流の新しいバージョン（{now.astimezone():%Y-%m-%d %H:%M}）\n\n"
        "1日1回の点検で、待っていたパッケージに、公開から1日以上たった新しいバージョンが見つかった。\n"
        f"`## {wi_constants.RECHECK_PROCEDURE_HEADING}`の条件を確かめ、届かなければ下のコマンドで次のバージョンを待つ。\n\n"
        + "\n".join(rows)
        + f"\n\n```sh\natk wi return-to-inbox {name} {options}\n```\n"
    )


def _with_section(text: str, section: str) -> str:
    body, comment = user_comment.split_before_user_comment(text)
    offset = entry_edit.result_heading_offset(body)
    raw = body.encode("utf-8")
    head, tail = (raw, b"") if offset is None else (raw[:offset], raw[offset:])
    kept = tail.decode("utf-8") + comment
    return f"{head.decode('utf-8').rstrip()}\n\n{section}" + (f"\n{kept}" if kept else "")


def _updated(name: str, text: str, found: Mapping[str, Release | None], now: datetime.datetime) -> tuple[str, bool] | None:
    parsed = wi_frontmatter.parse_frontmatter(text)
    if parsed is None:
        return None
    data, body = parsed
    waited = waits.release_wait(data)
    if data.get("state") != wi_constants.WI_STATE_INBOX or not waited:
        return None
    section = _section(name, waited, found, now)
    if section is None:
        return (wi_frontmatter.serialize_frontmatter(data, body), False) if waits.extend_release_wait(data, now) else None
    waits.clear_deadline(data)
    return _with_section(wi_frontmatter.serialize_frontmatter(data, body), section), True


def _waiting(entries: Iterable[entry_index.IndexedEntry]) -> dict[pathlib.Path, tuple[str, ...]]:
    return {
        row.path: waited
        for row in entries
        if row.state == wi_constants.WI_STATE_INBOX
        and (waited := waits.release_wait(row.metadata))
        and publication_scope.responsible(str(row.metadata.get("target_repo")))
    }


def check(
    notes: pathlib.Path,
    directory: pathlib.Path,
    entries: Iterable[entry_index.IndexedEntry],
    now: datetime.datetime,
    *,
    read_release: Read = read,
) -> tuple[list[str], list[str]]:
    """バージョンを読む間は同期のロックを持たず、書く直前に取り直した本文で、まだ同じ待ちかを確かめ直す。
    pyfltr: allow-comment(判断の理由)
    """
    waiting = _waiting(entries)
    packages = {waits.split_release(value)[0] for waited in waiting.values() for value in waited}
    found, failed = _read_all(packages, now, read_release)
    failures = _repeated_failures(directory, failed)
    if not found:
        return [], failures
    woken: list[str] = []
    with wi_sync.DEFAULT_STORAGE.mutation(notes) as mutation:
        written = []
        for path in waiting:
            if not path.is_file():
                continue
            updated = _updated(path.name, path.read_text(encoding="utf-8"), found, now)
            if updated is None:
                continue
            text, changed = updated
            wi_frontmatter.write_entry_text(path, text)
            written.append(path.relative_to(notes).as_posix())
            if changed:
                woken.append(path.name)
        if written:
            mutation.commit(f"process-loop: 上流のバージョンを待つWI{len(written)}件を更新する", written)
    return woken, failures
