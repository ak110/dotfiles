import argparse
import datetime
import re
from collections.abc import Collection, Iterable, Mapping

from agent_toolkit._atk.wi import headings
from agent_toolkit._atk.wi import user_comment as _wi_user_comment
from agent_toolkit._atk.wi import uwi_scan as _wi_uwi_scan
from agent_toolkit._atk.wi.constants import (
    WI_ACTIVE_STATES,
    WI_PROCESSABLE_STATES,
    WI_STATE_ADOPTED,
    WI_STATE_HOLD,
    WI_STATE_REJECTED,
    WI_STATES,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
)
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.frontmatter import has_merge_branch
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote as _git_remote

STATE_FILTER_CHOICES = ("all", "active", "processable", *WI_STATES)


def parse_state_filter(value: str) -> str:
    parts = [part.strip() for part in value.split(",")]
    if not parts or any(not part for part in parts):
        raise argparse.ArgumentTypeError(
            Check.MISTAKE.explain(f"状態の指定が空です: {value!r}（選択肢: {', '.join(STATE_FILTER_CHOICES)}）")
        )
    invalid = [part for part in parts if part not in STATE_FILTER_CHOICES]
    if invalid:
        raise argparse.ArgumentTypeError(
            Check.MISTAKE.explain(f"不正な状態です: {', '.join(invalid)}（選択肢: {', '.join(STATE_FILTER_CHOICES)}）")
        )
    return ",".join(parts)


_CLOSED_STATES = f"{WI_STATE_ADOPTED},{WI_STATE_REJECTED}"
_READ_STATE_ALIASES = {
    **dict.fromkeys(("open", "unprocessed", "unresolved", "pending"), "active"),
    **dict.fromkeys(("held", "waiting"), WI_STATE_HOLD),
    **dict.fromkeys(("closed", "done"), _CLOSED_STATES),
}


def parse_read_state_filter(value: str) -> str:
    return parse_state_filter(",".join(_READ_STATE_ALIASES.get(part.strip(), part) for part in value.split(",")))


def _values(value: str | Iterable[str]) -> tuple[str, ...]:
    return (value,) if isinstance(value, str) else tuple(value)


def resolve_states(statuses: str | Iterable[str]) -> tuple[str, ...]:
    selected: set[str] = set()
    for raw in _values(statuses):
        for status in (part.strip() for part in raw.split(",") if part.strip()):
            if status == "active":
                selected.update(WI_ACTIVE_STATES)
            elif status == "processable":
                selected.update(WI_PROCESSABLE_STATES)
            elif status == "all":
                selected.update(WI_STATES)
            else:
                selected.add(status)
    return tuple(state for state in WI_STATES if state in selected)


_CLOSED_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _closed_timestamp(value: object) -> datetime.datetime | None:
    if not isinstance(value, str) or not _CLOSED_TIMESTAMP.fullmatch(value):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def parse_closed_timestamp(value: str) -> datetime.datetime:
    parsed = _closed_timestamp(value)
    if parsed is None:
        raise argparse.ArgumentTypeError(
            Check.MISTAKE.explain(
                "日付と時刻をTで区切り、時差付きのISO 8601拡張形式で指定してください（例: 2026-12-14T00:00:00+09:00）。"
            )
        )
    return parsed


_DATED_FILENAME = re.compile(r"(\d{8})-\d{6}-\d{3}\.md")


def submitted_matches(name: str, since: datetime.date | None) -> bool:
    if since is None:
        return True
    match = _DATED_FILENAME.fullmatch(name)
    if match is None:
        return False
    try:
        return datetime.date.fromisoformat(match[1]) >= since
    except ValueError:
        return False


def closed_matches(
    text: str,
    state: str,
    entry_type: str | None,
    since: datetime.datetime | None,
    until: datetime.datetime | None,
) -> bool:
    timestamp = closed_timestamp(text, state, entry_type)
    return timestamp is not None and (since is None or timestamp >= since) and (until is None or timestamp < until)


def closed_timestamp(text: str, state: str, entry_type: str | None) -> datetime.datetime | None:
    if state not in (WI_STATE_ADOPTED, WI_STATE_REJECTED) or (parsed := parse_frontmatter(text)) is None:
        return None
    metadata, body = parsed
    if records_adoption(metadata, state, entry_type):
        return adopted_timestamp(metadata)
    return _result_timestamp(body, state)


def records_adoption(metadata: Mapping[str, object], state: str, entry_type: str | None) -> bool:
    return state == WI_STATE_ADOPTED and entry_type == WI_TYPE_AWI and "adopted_at" in metadata


def adopted_timestamp(metadata: Mapping[str, object]) -> datetime.datetime | None:
    return _closed_timestamp(metadata["adopted_at"])


def _result_timestamp(body: str, state: str) -> datetime.datetime | None:
    lines = [item.partition("\n")[0] for item in headings.last_h2_section_items(body, "処理結果")]
    outcome_prefix = "- 採否:"
    time_prefix = "- 処理日時:"
    # 閉じたUWIへの返信（`uwi.py`の`_post_user_answer`）は前の回の採否を残して開き直すため、最後の採否から後ろだけを読む。
    # pyfltr: allow-comment(連動先)
    last = max((index for index, line in enumerate(lines) if line.startswith(outcome_prefix)), default=None)
    if last is None or lines[last].removeprefix(outcome_prefix).strip() != state:
        return None
    times = [line.removeprefix(time_prefix).strip() for line in lines[last:] if line.startswith(time_prefix)]
    return _closed_timestamp(times[0]) if len(times) == 1 else None


def answered_matches(entry_type: str | None, text: str, answered_filters: str | Iterable[str]) -> bool:
    filters = set(_values(answered_filters))
    if "all" in filters:
        return True
    if entry_type != WI_TYPE_UWI or _wi_uwi_scan.is_report(text):
        return False
    answered = _wi_uwi_scan.is_uwi_answered(text)
    return (answered and "yes" in filters) or (not answered and "no" in filters)


def user_comment_matches(text: str, user_comment_filter: str) -> bool:
    if user_comment_filter == "all":
        return True
    return _wi_user_comment.has_user_comment(text) == (user_comment_filter == "yes")


def normalized_source(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


SOURCE_ALL = "all"
SOURCE_HUMAN = "human"
SOURCE_AGENT = "agent"
SOURCE_CATEGORIES = (SOURCE_ALL, SOURCE_HUMAN, SOURCE_AGENT)


def source_matches_any(entry_source: object, filter_values: str | Iterable[str] | None) -> bool:
    if filter_values is None:
        return True
    source = normalized_source(entry_source)
    category = SOURCE_AGENT if source else SOURCE_HUMAN
    values = _values(filter_values)
    if any(value.startswith("!") and value[1:] == source for value in values):
        return False
    positive = {value for value in values if not value.startswith("!")}
    return (
        not positive
        or SOURCE_ALL in positive
        or category in positive
        or (source not in SOURCE_CATEGORIES and source in positive)
    )


def merge_branch(kind: str | None, metadata: Mapping[str, object]) -> str | None:
    value = metadata.get("merge_branch")
    return value if kind == WI_TYPE_AWI and isinstance(value, str) and has_merge_branch(metadata) else None


def merge_branch_of_text(kind: str | None, text: str) -> str | None:
    parsed = parse_frontmatter(text)
    return None if parsed is None else merge_branch(kind, parsed[0])


def is_integration_lane(names: Collection[str], merge_names: Collection[str]) -> bool:
    return bool(names) and set(names) <= set(merge_names)


def merge_branch_matches(branch: str | None, filter_value: str) -> bool:
    return filter_value == "all" or (branch is not None) == (filter_value == "yes")


def is_merge_pending(state: str, branch: str | None) -> bool:
    return branch is not None and state in WI_ACTIVE_STATES


class TargetRepoMatcher:
    def __init__(
        self,
        filter_values: str | Iterable[str] | None,
        *,
        resolver_cache: dict[str, str | None] | None = None,
    ) -> None:
        self._cache = {} if resolver_cache is None else resolver_cache
        values = () if filter_values is None else _values(filter_values)
        self.active = bool(values)
        self._canonical: set[str] = set()
        self._raw: set[str] = set()
        for value in values:
            canonical = _git_remote.canonical_repo(value, self._cache)
            if canonical is None:
                self._raw.add(value)
            else:
                self._canonical.add(canonical)

    def matches(self, entry_target_repo: object) -> bool:
        if not self.active:
            return True
        if not isinstance(entry_target_repo, str):
            return False
        if entry_target_repo in self._raw:
            return True
        return bool(self._canonical) and _git_remote.canonical_repo(entry_target_repo, self._cache) in self._canonical


def selection_matches(
    *,
    kind: str | None,
    kinds: set[str],
    text: str,
    target_repo: object,
    repository: TargetRepoMatcher,
    answered: str | Iterable[str],
    source: str | None,
    sources: str | Iterable[str] | None,
    allow_missing_repo_for_unknown_kind: bool = False,
) -> bool:
    return (
        ("all" in kinds or kind in kinds)
        and ((allow_missing_repo_for_unknown_kind and kind is None) or repository.matches(target_repo))
        and answered_matches(kind, text, answered)
        and source_matches_any(source, sources)
    )
