from __future__ import annotations

import datetime
import json
import subprocess
from collections.abc import Mapping
from typing import Any, Literal

import pydantic

from agent_toolkit._atk import config_settings, payg_peers
from agent_toolkit._common import payg_budget, payg_spending, state_paths
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_resolution


class _Departure(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True)
    op: Literal["departure"]
    engine: Literal["claude", "codex", "gemini"]
    account: str
    week: str


class _Message(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True)
    op: Literal["reserve", "inspect"]
    engine: Literal["claude", "codex", "gemini"]
    account: str
    members: tuple[str, ...]
    nonce: str


def _hosts() -> tuple[str, ...]:
    return config_settings.parse_remote_hosts(config_resolution.resolve_mutable_setting("remote_hosts"))


def _id(host: str) -> str:
    return host.rsplit("@", 1)[-1].casefold()


def _routes(hosts: tuple[str, ...]) -> dict[str, str]:
    result = {_id(host): host for host in hosts}
    if len(result) != len(hosts):
        raise ValueError(Check.AUTHORITY.explain("共有財布の登録IDが重複している"))
    return result


def _members(status: payg_budget.PaygBudgetStatus) -> tuple[str, ...]:
    if (
        not status.wallet_protocol
        or not status.shared_hosts
        or status.shared_unresolved
        or status.missing_hosts
        or status.stale_hosts
    ):
        raise ValueError(Check.AUTHORITY.explain("共有する端末を確認できない"))
    return tuple(sorted({_id(payg_spending.default().host), *_routes(status.shared_hosts)}))


def _call(target: str, message: _Message) -> Mapping[str, Any]:
    data = message.model_dump(mode="json")
    if target == _id(payg_spending.default().host):
        return dispatch(data)
    host = _routes(_hosts()).get(target)
    if not host:
        raise ValueError(Check.AUTHORITY.explain("共有先を照合できない"))
    from agent_toolkit._atk.ssh import config_access  # noqa: PLC0415

    return config_access.wallet_rpc(host, data)


def reserve(status: payg_budget.PaygBudgetStatus, amount: int, margin: int) -> str:
    spending = payg_spending.default()
    try:
        members = _members(status)
        nonce = spending.claim(status.engine, members, amount, margin)
        try:
            message = _Message.model_validate(
                {"op": "reserve", "engine": status.engine, "account": status.account, "members": members, "nonce": nonce}
            )
            if _call(members[0], message).get("nonce") != nonce:
                raise ValueError(Check.AUTHORITY.explain("代表の応答が要求と一致しない"))
        except BaseException:
            spending.withdraw(nonce)
            raise
        return nonce
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise payg_spending.Refused(Check.AUTHORITY.explain("登録済み代表で共有財布の未計上の見込みを確認できない")) from exc


def _own_status(message: _Message) -> payg_budget.PaygBudgetStatus:
    engine = message.engine
    account = payg_budget.parse_account(config_resolution.resolve_mutable_setting(payg_budget.account_setting_key(engine)))
    budget = config_resolution.resolve_mutable_setting(payg_budget.budget_setting_key(engine))
    if not account or account != message.account or payg_budget.parse_budget(budget) == 0:
        raise ValueError(Check.AUTHORITY.explain("共有財布を許可していない"))
    return payg_budget.check_payg_budget(engine, budget, account=account, now=datetime.datetime.now(datetime.UTC))


def _issue(message: _Message, hosts: tuple[str, ...]) -> dict[str, Any]:
    spending = payg_spending.default()
    own = _id(spending.host)
    if own != message.members[0]:
        raise ValueError(Check.AUTHORITY.explain("共有財布の代表ではない"))
    path = state_paths.lock_dir() / "payg-issue.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        acquire_lock(handle)
        try:
            if _hosts() != hosts:
                raise ValueError(Check.AUTHORITY.explain("共有財布の登録先が確認中に変わった"))
            query = message.model_copy(update={"op": "inspect"})
            observations = []
            for host in message.members:
                if host == own:
                    observations.append(spending.observe(_own_status(message), own, message.members))
                    continue
                item = payg_spending.Observation.model_validate_json(json.dumps(_call(host, query)))
                if item.host != host or item.members != message.members or item.week != payg_budget.week_start_jst().date():
                    raise ValueError(Check.AUTHORITY.explain("登録先と共有財布の構成が一致しない"))
                observations.append(item)
            if not spending.issue(message.nonce, message.members, tuple(observations)):
                raise ValueError(Check.AUTHORITY.explain("共有財布の週予算から発行できない"))
        finally:
            release_lock(handle)
    return {"nonce": message.nonce}


def dispatch(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("op") == "departure":
        request = _Departure.model_validate(payload)
        week = payg_budget.week_start_jst()
        spending = payg_spending.default()
        account = payg_budget.parse_account(
            config_resolution.resolve_mutable_setting(payg_budget.account_setting_key(request.engine))
        )
        clear = (
            bool(account)
            and account != request.account
            and request.week == week.isoformat()
            and spending.inactive_since(request.engine, request.account, week)
        )
        return {"host": _id(spending.host), "week": week.isoformat(), "clear": clear}
    message = _Message.model_validate_json(json.dumps(payload))
    own = _own_status(message)
    hosts = _hosts()
    if _members(payg_peers.shared_status(own, hosts, refresh=True)) != message.members:
        raise ValueError(Check.AUTHORITY.explain("共有財布の登録先が違う"))
    if message.op == "reserve":
        return _issue(message, hosts)
    spending = payg_spending.default()
    return spending.observe(own, _id(spending.host), message.members).model_dump(mode="json")
