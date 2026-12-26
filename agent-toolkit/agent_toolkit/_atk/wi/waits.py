from __future__ import annotations

import datetime
import pathlib
import re
from collections.abc import Iterable, Mapping, MutableMapping

from agent_toolkit._atk.wi.constants import (
    DEFERRAL_LIMIT,
    RECHECK_INTERVAL_HOURS,
    RECHECK_PROCEDURE_HEADING,
    RELEASE_WAIT_DAYS,
    WI_ACTIVE_STATES,
    WI_COOLDOWN_COUNT_KEY,
    WI_COOLDOWN_REASON_KEY,
    WI_COOLDOWN_RECHECK_KEY,
    WI_NEXT_STEP_MISSING_KEY,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
    WI_UPSTREAM_RELEASES_KEY,
    normalized_wi_type,
)
from agent_toolkit._atk.wi.frontmatter import has_merge_branch
from agent_toolkit._atk.wi.layout import entry_path, entry_state_of
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import display_time
from agent_toolkit._common.rejection import Check

COOLDOWN_REASON_NEXT_ACTION = (
    "--cooldown-reasonに、期限の時刻の根拠を1行で渡す"
    "（例: 利用枠の回復時刻が12-10 09:00と画面に出ている）。"
    "PyPIかnpmの新しいバージョンの公開を待つ時は--wait-releaseを、ほかの時刻の分からない外部の出来事を待つ時は--recheckを、"
    "期限の代わりに指定する。"
    "作業で解ける条件は担当を割り当てるか`atk wi set-dependencies`で依存を付ける。"
    "手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある"
)

_RECHECK_HEADING = re.compile(rf"^## {re.escape(RECHECK_PROCEDURE_HEADING)}\s*$", re.MULTILINE)

_DEADLINE_KEYS = ("cooldown_until", WI_COOLDOWN_REASON_KEY, WI_COOLDOWN_RECHECK_KEY, WI_UPSTREAM_RELEASES_KEY)
_PACKAGE = r"pypi:[A-Za-z0-9][A-Za-z0-9._-]*|npm:(?:@[a-z0-9~-][a-z0-9._~-]*/)?[A-Za-z0-9~-][A-Za-z0-9._~-]*"
_RELEASE = re.compile(rf"(?P<package>{_PACKAGE})@(?P<version>[0-9]+(?:\.[0-9]+)*(?:\.post[0-9]+)?)")
_RELEASE_REASON_HEAD = "上流の新しい"
_RELEASE_REASON = f"{_RELEASE_REASON_HEAD}バージョンの公開を待つ（1日1回の点検がバージョンを確かめ、期限も延ばす）"


def split_release(value: str) -> tuple[str, str]:
    matched = _RELEASE.fullmatch(value)
    if matched is None:
        raise WebInputError(
            Check.MISTAKE.explain(f"--wait-releaseの書き方が不正です: {value}"),
            next_action=(
                "`pypi:<名前>@<確かめ終えたバージョン>`か`npm:<名前>@<確かめ終えたバージョン>`で、安定版の番号を指定する"
                "（例: pypi:dill@0.4.1、npm:@scope/name@1.2.3）"
            ),
        )
    return matched["package"], matched["version"]


def normalize_releases(values: Iterable[str] | None) -> tuple[str, ...]:
    releases = tuple(dict.fromkeys(value.strip() for value in values or ()))
    packages = [split_release(value)[0] for value in releases]
    if repeated := sorted({name for name in packages if packages.count(name) > 1}):
        raise WebInputError(
            Check.MISTAKE.explain(f"--wait-releaseに同じパッケージが2回あります: {'、'.join(repeated)}"),
            next_action="パッケージごとに、確かめ終えた最新のバージョンを1つだけ指定する",
        )
    return releases


def normalize_reason(value: str | None, *, option: str) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise WebInputError(Check.MISTAKE.explain(f"{option}が空です"), next_action=f"{option}へ空でない1行の文を渡す")
    if "\n" in stripped or "\r" in stripped:
        raise WebInputError(
            Check.MISTAKE.explain(f"{option}に改行が含まれています"), next_action=f"{option}へ改行を含まない1行の文を渡す"
        )
    return stripped


def require_cooldown_reason(reason: str | None, *, deadline_option: str) -> str:
    if reason is None or not reason.strip():
        raise WebInputError(
            Check.MISTAKE.explain(f"{deadline_option}には期限の時刻の根拠（--cooldown-reason）が必要です"),
            next_action=COOLDOWN_REASON_NEXT_ACTION,
        )
    normalized = normalize_reason(reason, option="--cooldown-reason")
    assert normalized is not None
    return normalized


def reject_reason_without_deadline(reason: str | None, *, deadline_option: str) -> None:
    if reason is not None:
        raise WebInputError(
            Check.MISTAKE.explain(f"--cooldown-reasonは{deadline_option}で期限を付ける時だけ指定できます"),
            next_action=f"期限を付けるなら{deadline_option}を一緒に指定し、付けないなら--cooldown-reasonを外して再実行する",
        )


def validate_cooldown_options(
    until: str | None, reason: str | None, recheck: bool, *, deadline_option: str, releases: tuple[str, ...] = ()
) -> str | None:
    if releases and (until or recheck):
        raise WebInputError(
            Check.MISTAKE.explain(f"--wait-releaseは{deadline_option}・--recheckと同時に指定できません"),
            next_action="バージョンの公開を待つなら--wait-releaseだけを指定する",
        )
    if recheck and until:
        raise WebInputError(
            Check.MISTAKE.explain(f"--recheckと{deadline_option}は同時に指定できません"),
            next_action=f"時刻が分かっていれば{deadline_option}と--cooldown-reasonを、分からなければ--recheckだけを指定する",
        )
    if recheck or releases:
        reject_reason_without_deadline(reason, deadline_option=deadline_option)
        return None
    if until:
        return require_cooldown_reason(reason, deadline_option=deadline_option)
    reject_reason_without_deadline(reason, deadline_option=deadline_option)
    return None


def require_recheck_procedure(body: str, name: str, *, option: str = "--recheck", unsaved: bool = False) -> None:
    if _RECHECK_HEADING.search(body) is None:
        raise WebInputError(
            Check.MISTAKE.explain(f"{option}を付ける項目は本文に`## {RECHECK_PROCEDURE_HEADING}`の見出しが必要です: {name}"),
            next_action=(
                f"待つ条件を確かめるコマンドか手順を書いた`## {RECHECK_PROCEDURE_HEADING}`の節を"
                + (
                    "原稿に足してから再実行する"
                    if unsaved
                    else "`atk wi edit <ファイル名> --append --body-file <原稿>`で追記してから再実行する"
                )
            ),
        )


def recheck_count(data: MutableMapping[str, object]) -> int:
    value = data.get(WI_COOLDOWN_RECHECK_KEY)
    try:
        return max(int(str(value)), 0) if value is not None else 0
    except ValueError:
        return 0


def set_known_deadline(data: MutableMapping[str, object], until: str, reason: str) -> None:
    for key in _DEADLINE_KEYS:
        data.pop(key, None)
    data["cooldown_until"] = until
    data.pop(WI_NEXT_STEP_MISSING_KEY, None)
    data[WI_COOLDOWN_REASON_KEY] = reason


def set_recheck(data: MutableMapping[str, object], body: str, name: str, now: datetime.datetime) -> None:
    require_recheck_procedure(body, name)
    count = recheck_count(data) + 1
    for key in _DEADLINE_KEYS:
        data.pop(key, None)
    deadline = now.astimezone(datetime.UTC).replace(microsecond=0) + datetime.timedelta(hours=RECHECK_INTERVAL_HOURS)
    data["cooldown_until"] = deadline.isoformat()
    data.pop(WI_NEXT_STEP_MISSING_KEY, None)
    data[WI_COOLDOWN_RECHECK_KEY] = str(count)


def set_release_wait(
    data: MutableMapping[str, object], releases: tuple[str, ...], body: str, name: str, now: datetime.datetime
) -> None:
    """期限も併せて付けるのは、このキーを知らないバージョンの`atk`にも待たせ、点検が止まった時は期限で着手できるようにするためである。
    pyfltr: allow-comment(判断の理由)
    """
    require_recheck_procedure(body, name, option="--wait-release")
    clear_deadline(data)
    data["cooldown_until"] = _release_deadline(now)
    data[WI_COOLDOWN_REASON_KEY] = _RELEASE_REASON
    data[WI_UPSTREAM_RELEASES_KEY] = list(releases)
    data.pop(WI_NEXT_STEP_MISSING_KEY, None)


def _release_deadline(now: datetime.datetime) -> str:
    deadline = now.astimezone(datetime.UTC).replace(microsecond=0) + datetime.timedelta(days=RELEASE_WAIT_DAYS)
    return deadline.isoformat()


def release_wait(data: Mapping[str, object]) -> tuple[str, ...]:
    """根拠も照らすのは、このキーを知らないバージョンの`atk`で別の待ちに替えると、キーだけが残るためである。
    pyfltr: allow-comment(判断の理由)
    """
    releases = data.get(WI_UPSTREAM_RELEASES_KEY)
    if not str(data.get(WI_COOLDOWN_REASON_KEY)).startswith(_RELEASE_REASON_HEAD) or data.get("cooldown_until") is None:
        return ()
    return tuple(str(value) for value in releases) if isinstance(releases, list) else ()


def extend_release_wait(data: MutableMapping[str, object], now: datetime.datetime) -> bool:
    """過ぎた期限を延ばさないのは、期限で着手して続きを残して戻したWIを、また候補から隠さないためである。
    pyfltr: allow-comment(判断の理由)
    """
    deadline = display_time.parse_aware(data.get("cooldown_until"))
    if deadline is None or not now < deadline < now + datetime.timedelta(days=RELEASE_WAIT_DAYS / 2):
        return False
    data["cooldown_until"] = _release_deadline(now)
    return True


def clear_deadline(data: MutableMapping[str, object]) -> None:
    for key in _DEADLINE_KEYS:
        data.pop(key, None)


def deferral_count(data: Mapping[str, object]) -> int:
    value = data.get(WI_COOLDOWN_COUNT_KEY)
    try:
        return max(int(str(value)), 0) if value is not None else 0
    except ValueError:
        return 0


def count_deferral(data: MutableMapping[str, object], name: str) -> None:
    count = deferral_count(data)
    if count >= DEFERRAL_LIMIT:
        raise WebInputError(
            Check.MISTAKE.explain(f"{name}は既に{count}回見送られており、{count + 1}回目の見送りは受け付けない"),
            next_action=(
                "次のどれかで決着させる。"
                "(1) できた分を`atk wi adopt`で採用し、残りは具体的な修正案を持つ小さなAWIへ切り出す。"
                "(2) `atk wi reject`で不採用にする。"
                "(3) ユーザーの判断が要るなら事前承認型のUWIを起こし、`atk wi set-dependencies`でその依存にする。"
                "手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある"
            ),
        )
    data[WI_COOLDOWN_COUNT_KEY] = str(count + 1)


def reset_deferrals(data: MutableMapping[str, object]) -> None:
    data.pop(WI_COOLDOWN_COUNT_KEY, None)


def basis_line(data: Mapping[str, object]) -> str | None:
    if data.get("cooldown_until") is None:
        return None
    if releases := release_wait(data):
        return (
            f"{WI_UPSTREAM_RELEASES_KEY}: {'、'.join(releases)}"
            "（これより新しいバージョンの公開待ち。cooldown_untilは点検が延ばす）"
        )
    recheck = data.get(WI_COOLDOWN_RECHECK_KEY)
    if recheck is not None:
        return f"cooldown_recheck: {recheck}（時刻の分からない出来事の再確認待ち。数値は待ち直した回数）"
    return f"cooldown_reason: {data.get(WI_COOLDOWN_REASON_KEY) or '未記録'}"


def flag_missing_next_step(data: MutableMapping[str, object], private_notes: pathlib.Path, now: datetime.datetime) -> None:
    """次の一手を渡さずに処理中から戻すWIへ印を付ける。

    UWIの印は、受け取りだけを返して止まった返事を候補に残すために使う。
    前の回の次の一手、済んだ依存、過ぎた期限はfrontmatterに残るが、今回の続きを示さないため数えない。
    pyfltr: allow-comment(判断の理由)
    """
    data.pop(WI_NEXT_STEP_MISSING_KEY, None)
    if normalized_wi_type(data.get("type")) == WI_TYPE_UWI:
        data[WI_NEXT_STEP_MISSING_KEY] = True
        return
    if normalized_wi_type(data.get("type")) != WI_TYPE_AWI or has_merge_branch(data):
        return
    deadline = display_time.parse_aware(data.get("cooldown_until"))
    if deadline is not None and deadline > now.astimezone():
        return
    dependencies = data.get("depends_on")
    if isinstance(dependencies, list) and any(_is_open(private_notes, str(name)) for name in dependencies):
        return
    data[WI_NEXT_STEP_MISSING_KEY] = True


def _is_open(private_notes: pathlib.Path, name: str) -> bool:
    path = entry_path(private_notes, name)
    return path.is_file() and entry_state_of(path) in WI_ACTIVE_STATES
