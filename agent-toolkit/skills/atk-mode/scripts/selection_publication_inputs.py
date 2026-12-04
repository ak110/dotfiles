from __future__ import annotations

from collections.abc import Collection, Mapping
from functools import partial

from agent_toolkit._atk.selection_validation import is_string_list
from selection_check_inputs import Call
from selection_readings import Possibilities, Reading, Resolved, Unresolved, all_values


def _invalid_dependencies(pending: Reading[tuple[str, ...]], source: Reading[tuple[str, ...]]) -> Reading[bool]:
    if isinstance(pending, Unresolved):
        return pending
    if isinstance(source, Unresolved):
        return source
    return Resolved(bool(set(pending.value) - set(source.value)))


def _membership(
    supplied: object,
    pending: Reading[tuple[str, ...]],
    source: Reading[tuple[str, ...]],
) -> Reading[bool]:
    if supplied == [] or isinstance(source, Resolved) and not source.value:
        return Resolved(False)
    if isinstance(pending, Unresolved):
        return pending
    if isinstance(source, Unresolved):
        return source
    return Resolved(not set(pending.value).isdisjoint(source.value))


def _diagnose_dependencies(result: Reading[bool], message: str) -> str | None:
    assert isinstance(result, Resolved)
    return message if result.value else None


def publication_input(
    waiting: object,
    sources: Mapping[str, Possibilities[tuple[str, ...]]],
    unavailable: Collection[str] = (),
) -> tuple[dict[str, list[Call]], Reading[set[str]]]:
    calls: dict[str, list[Call]] = {key: [] for key in ("waiting-shape", "waiting-first", "waiting-second")}
    calls["waiting-shape"].append(
        Call(
            lambda: None if isinstance(waiting, dict) else "公開待ちは後続WIから未成立の先行WI一覧への写像で指定する",
            unavailable,
        )
    )
    if not isinstance(waiting, dict) or unavailable:
        reading = Unresolved("公開待ちが写像として読めない")
        for key in ("waiting-first", "waiting-second"):
            calls[key].append(Call(lambda: None, readings={"公開待ちの写像": reading}))
        return calls, reading

    contributions: dict[str, Reading[bool]] = {}
    for name, supplied in sorted(waiting.items(), key=lambda item: (str(item[0]), type(item[0]).__name__)):
        message = f"{name}: 公開待ちには元WIの未成立の依存先だけを指定する"
        source = sources.get(name) if isinstance(name, str) else None
        pending = (
            Resolved(tuple(supplied))
            if is_string_list(supplied) and supplied
            else Unresolved("公開待ちが空か、値を文字列の列として読めない")
        )
        errors = [message] if source is None or isinstance(pending, Unresolved) else []
        source_input = source if source is not None else Possibilities[tuple[str, ...]]((Resolved(()),), "")
        full_source = source_input.agreement()
        if isinstance(full_source, Unresolved):
            errors.append(full_source.reason)
        calls["waiting-first"].append(Call(lambda messages=errors: messages, subject=str(name)))
        result = source_input.project(partial(_invalid_dependencies, pending))
        calls["waiting-second"].append(
            Call(
                partial(_diagnose_dependencies, result, message),
                subject=str(name),
                readings={
                    "公開待ちの依存列": pending,
                    "候補原本の依存": result if isinstance(pending, Resolved) else full_source,
                },
            )
        )
        if isinstance(name, str) and source is not None:
            contribution = source.project(partial(_membership, supplied, pending))
            contributions[name] = (
                Unresolved(f"{name}: {contribution.reason}") if isinstance(contribution, Unresolved) else contribution
            )
    effective = all_values(contributions)
    if isinstance(effective, Unresolved):
        return calls, effective
    return calls, Resolved({name for name, applies in effective.value.items() if applies})
