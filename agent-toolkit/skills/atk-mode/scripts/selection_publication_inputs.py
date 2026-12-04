from __future__ import annotations

from collections.abc import Collection, Mapping
from functools import partial

from agent_toolkit._atk.selection_validation import is_string_list
from selection_check_inputs import Call
from selection_readings import Reading, Resolved, Unresolved, all_values


def _invalid_dependencies(message: str, pending: Reading[tuple[str, ...]], source: Reading[tuple[str, ...]]) -> str | None:
    assert isinstance(pending, Resolved) and isinstance(source, Resolved)
    return message if set(pending.value) - set(source.value) else None


def _contribution(
    name: str,
    supplied: object,
    pending: Reading[tuple[str, ...]],
    source: Reading[tuple[str, ...]] | None,
) -> Reading[tuple[str, ...]]:
    if source is None or supplied == []:
        return Resolved(())
    if isinstance(pending, Unresolved):
        return Unresolved(f"{name}: {pending.reason}")
    if isinstance(source, Unresolved):
        return source
    return Resolved(tuple(value for value in pending.value if value in source.value))


def publication_input(
    waiting: object,
    sources: Mapping[str, Reading[tuple[str, ...]]],
    unavailable: Collection[str] = (),
) -> tuple[dict[str, list[Call]], Reading[dict[str, tuple[str, ...]]]]:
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

    contributions: dict[str, Reading[tuple[str, ...]]] = {}
    for name, supplied in sorted(waiting.items(), key=lambda item: (str(item[0]), type(item[0]).__name__)):
        message = f"{name}: 公開待ちには元WIの未成立の依存先だけを指定する"
        source = sources.get(name) if isinstance(name, str) else None
        pending = (
            Resolved(tuple(supplied))
            if is_string_list(supplied) and supplied
            else Unresolved("公開待ちが空か、値を文字列の列として読めない")
        )
        errors = [message] if source is None or isinstance(pending, Unresolved) else []
        if isinstance(source, Unresolved):
            errors.append(source.reason)
        calls["waiting-first"].append(Call(lambda messages=errors: messages, subject=str(name)))
        source_input = source if source is not None else Resolved[tuple[str, ...]](())
        calls["waiting-second"].append(
            Call(
                partial(_invalid_dependencies, message, pending, source_input),
                subject=str(name),
                readings={"公開待ちの依存列": pending, "候補原本の依存": source_input},
            )
        )
        if isinstance(name, str) and source is not None:
            contributions[name] = _contribution(name, supplied, pending, source)
    effective = all_values(contributions)
    if isinstance(effective, Unresolved):
        return calls, effective
    return calls, Resolved({name: dependencies for name, dependencies in effective.value.items() if dependencies})
