"""共有財布の発行と照合。SSHの着信側では送信元を名乗る値も、要求額も信用しない。

代表が各登録先へ自分でSSH接続し、相手側で保存した要求と明細を読む。
要求元も同様に登録した代表への接続で得た領収書だけを採用する。
pyfltr: allow-comment
"""

from __future__ import annotations

import datetime
import hashlib
import json
import secrets
import subprocess
import time
from collections.abc import Mapping
from typing import Any, Literal, TypedDict

import pydantic

from agent_toolkit._atk import config_settings, payg_peers
from agent_toolkit._common import payg_budget, payg_spending, state_paths, usage_observation
from agent_toolkit._common import payg_wallet as wallet
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_resolution


class PinReply(TypedDict):
    host: str
    pin: dict[str, Any] | None


class ReviewReply(TypedDict):
    topology: dict[str, Any]
    review: dict[str, Any]
    accepted: bool
    reused: dict[str, Any] | None


class _Message(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True)
    op: Literal["review", "reserve", "inspect", "pin", "handoff"]
    topology: wallet.Topology
    nonce: str
    requests: tuple[wallet.Request, ...] = ()


class _Observation(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True)
    host: str
    topology: wallet.Topology
    week: datetime.date
    budget: wallet.MicroUSD | None
    observed: wallet.MicroUSD
    confirmed: wallet.MicroUSD
    outside_holds: wallet.MicroUSD
    reports: dict[str, wallet.Report]
    claim: wallet.Request | None
    review: wallet.Review | None = None


def _hosts() -> tuple[str, ...]:
    return config_settings.parse_remote_hosts(config_resolution.resolve_mutable_setting("remote_hosts"))


def _id(host: str) -> str:
    return host.rsplit("@", 1)[-1].casefold()


def _routes(hosts: tuple[str, ...]) -> dict[str, str]:
    result = {_id(host): host for host in hosts}
    if len(result) != len(hosts):
        raise ValueError(Check.AUTHORITY.explain("共有財布の登録IDが重複している"))
    return result


def _group(status: payg_budget.PaygBudgetStatus) -> wallet.Topology:
    if (
        not status.wallet_protocol
        or not status.shared_hosts
        or status.shared_unresolved
        or status.missing_hosts
        or status.stale_hosts
    ):
        raise ValueError(Check.AUTHORITY.explain("共有する端末を確認できない"))
    here = _id(payg_spending.default().host)
    members = (here, *_routes(status.shared_hosts))
    group = wallet.Topology.model_validate(
        {
            "wallet": {"engine": status.engine, "account": status.account, "environment": "shared:serve"},
            "generation": 1,
            "members": members,
        }
    )
    return group


def _pin(group: wallet.Topology, *, install: bool = False) -> wallet.Topology | None:
    with usage_observation.allocation_database(state_paths.state_dir(), write=True) as db:
        assert db is not None
        db.execute("CREATE TABLE IF NOT EXISTS payg_group(wallet TEXT PRIMARY KEY, topology TEXT NOT NULL)")
        key = group.wallet.model_dump_json()
        row = db.execute("SELECT topology FROM payg_group WHERE wallet=?", (key,)).fetchone()
        pinned = wallet.Topology.model_validate_json(row[0]) if row else None
        if install and pinned != group:
            if pinned and not _expansion(pinned, group):
                raise ValueError(Check.AUTHORITY.explain("確定済みの構成を変更できない"))
            db.execute("INSERT OR REPLACE INTO payg_group VALUES(?,?)", (key, group.model_dump_json()))
            return group
        return pinned


def _expansion(old: wallet.Topology, new: wallet.Topology) -> bool:
    return (
        old.wallet == new.wallet
        and set(old.members) < set(new.members)
        and old.generation + 1 == new.generation
        and old.representative != new.representative
    )


def _read_pin(host: str, group: wallet.Topology) -> wallet.Topology | None:
    data = _call(host, _Message(op="pin", topology=group, nonce=""))
    if data.get("host") != host or "pin" not in data:
        raise ValueError(Check.AUTHORITY.explain("登録先が違う"))
    return wallet.Topology.model_validate_json(json.dumps(data["pin"])) if data["pin"] is not None else None


def _plan(base: wallet.Topology) -> tuple[wallet.Topology, wallet.Topology | None]:
    pins = {host: _read_pin(host, base) for host in base.members}
    old = {p for p in pins.values() if p and p.members != base.members}
    if len(old) > 1:
        raise ValueError(Check.AUTHORITY.explain("旧世代を特定できない"))
    source = next(iter(old), None)
    target = pins[base.representative] or base
    if source:
        target = wallet.Topology(wallet=base.wallet, members=base.members, generation=source.generation + 1)
        if not _expansion(source, target) or any(pins[h] not in (source, target) for h in source.members):
            raise ValueError(Check.AUTHORITY.explain("旧世代の参加端末と一致しない"))
    if (
        target.wallet != base.wallet
        or target.members != base.members
        or any(p not in (None, source, target) for p in pins.values())
    ):
        raise ValueError(Check.AUTHORITY.explain("登録された世代が異なる"))
    return target, source


def _call(target: str, message: _Message) -> Mapping[str, Any]:
    data = message.model_dump(mode="json")
    if target == _id(payg_spending.default().host):
        return dispatch(data)
    host = _routes(_hosts()).get(target)
    if not host:
        raise ValueError(Check.AUTHORITY.explain("共有先を照合できない"))
    from agent_toolkit._atk.serve import settings_routes  # noqa: PLC0415

    return settings_routes.wallet_rpc(host, data)


def _same_turn(first: wallet.Request, second: wallet.Request) -> bool:
    """応答を失ったturnの再照会では、観測からの経過で変わる余裕だけを比較しない。pyfltr: allow-comment"""
    return first.key == second.key and first.estimate == second.estimate


def _exchange(group: wallet.Topology, request: wallet.Request | wallet.Review) -> Mapping[str, Any]:
    nonce = secrets.token_hex(32)
    root = state_paths.state_dir()
    with usage_observation.allocation_database(root, write=True) as db:
        assert db is not None
        db.execute("CREATE TABLE IF NOT EXISTS payg_pending(nonce TEXT PRIMARY KEY, topology TEXT, claim TEXT, expires REAL)")
        db.execute("DELETE FROM payg_pending WHERE expires<=?", (time.time(),))
        db.execute(
            "INSERT INTO payg_pending VALUES(?,?,?,?)",
            (nonce, group.model_dump_json(), request.model_dump_json(), time.time() + 90),
        )
    try:
        return _call(
            group.representative,
            _Message(op="reserve" if isinstance(request, wallet.Request) else "review", topology=group, nonce=nonce),
        )
    finally:
        with usage_observation.allocation_database(root, write=True) as db:
            assert db is not None
            db.execute("DELETE FROM payg_pending WHERE nonce=?", (nonce,))


def review_group(status: payg_budget.PaygBudgetStatus) -> wallet.Topology:
    return _plan(_group(status))[0]


def review(group: wallet.Topology, request: wallet.Review) -> bool | wallet.SharedDecision:
    try:
        response = _exchange(group, request)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(Check.AUTHORITY.explain("共有財布の見直しを確認できない")) from exc
    if response.get("topology") != group.model_dump(mode="json") or response.get("review") != request.model_dump(mode="json"):
        raise ValueError(Check.AUTHORITY.explain("共有財布の見直しが要求と一致しない"))
    if response.get("reused") is not None:
        saved = wallet.SharedDecision.model_validate_json(json.dumps(response["reused"]))
        if request.action not in ("claim", "confirm") or (saved.limit and saved.limit.engine != group.wallet.engine):
            raise ValueError(Check.AUTHORITY.explain("共有財布の決定が要求と一致しない"))
        return saved
    return response.get("accepted") is True


def reserve(status: payg_budget.PaygBudgetStatus, request: wallet.Request) -> wallet.Receipt:
    try:
        group, _ = _plan(_group(status))
        response = _exchange(group, request)
        receipt = wallet.Receipt.model_validate_json(json.dumps(response))
        if (
            receipt.topology != group
            or not _same_turn(receipt.request, request)
            or receipt.week != payg_budget.week_start_jst().date()
        ):
            raise ValueError(Check.AUTHORITY.explain("共有財布の領収書が要求と一致しない"))
        return receipt
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise payg_spending.Refused(Check.AUTHORITY.explain("登録済み代表で共有財布の仮計上を確認できない")) from exc


_PENDING = pydantic.TypeAdapter(wallet.Request | wallet.Review)


def _inspect(msg: _Message, own: payg_budget.PaygBudgetStatus, provider: str) -> _Observation:
    spending = payg_spending.default()
    observed, confirmed, outside_holds, reports = spending.member_observation(own, provider, msg.requests)
    claim = None
    with usage_observation.allocation_database(state_paths.state_dir(), write=False) as db:
        if db is not None and db.execute("SELECT 1 FROM sqlite_schema WHERE name='payg_pending'").fetchone():
            row = db.execute(
                "SELECT claim FROM payg_pending WHERE nonce=? AND topology=? AND expires>?",
                (msg.nonce, msg.topology.model_dump_json(), time.time()),
            ).fetchone()
            if row is not None:
                claim = _PENDING.validate_json(row[0])
    return _Observation(
        host=_id(spending.host),
        topology=msg.topology,
        week=own.week_start.date(),
        budget=None if own.budget_usd is None else int(own.budget_usd * payg_spending.MICRO_USD),
        observed=observed,
        confirmed=confirmed,
        outside_holds=outside_holds,
        reports=reports,
        claim=claim if isinstance(claim, wallet.Request) else None,
        review=claim if isinstance(claim, wallet.Review) else None,
    )


def _collect(
    msg: _Message, week: datetime.date, ledger: wallet.Ledger, active: frozenset[wallet.Receipt], owner: wallet.Topology
) -> tuple[list[_Observation], frozenset[wallet.Receipt]]:
    group = msg.topology
    observations = []
    remaining = set(active)
    requested = active | ledger.legacy_finished(owner, week)
    for host in group.members:
        local = [r for r in requested if r.request.host == host]
        query = _Message(op="inspect", topology=group, nonce=msg.nonce, requests=tuple(r.request for r in local))
        item = _Observation.model_validate_json(json.dumps(_call(host, query)))
        if item.host != host or item.topology != group or item.week != week or (item.claim and item.claim.host != host):
            raise ValueError(Check.AUTHORITY.explain("登録先と共有財布の構成が一致しない"))
        observations.append(item)
        for receipt in local:
            report = item.reports.get(receipt.request.key)
            if report is not None:
                if not ledger.report(owner, receipt, report):
                    raise ValueError(Check.AUTHORITY.explain("共有財布の実績を照合できない"))
                if report.phase != "running":
                    remaining.discard(receipt)
    return observations, frozenset(remaining)


def _handoff(msg: _Message, week: datetime.date, source: wallet.Topology | None) -> wallet.Transfer:
    here = _id(payg_spending.default().host)
    if source is None or here != source.representative:
        raise ValueError(Check.AUTHORITY.explain("旧代表が違う"))
    ledger = wallet.Ledger(state_paths.state_dir(), here)
    active = ledger.unsettled(source)
    if active is not None:
        _, remaining = _collect(msg, week, ledger, active, source)
        if remaining:
            raise ValueError(Check.AUTHORITY.explain("旧世代の実績を確定できない"))
    if not ledger.freeze(source, msg.topology, approved=True, idle_only=True) or (transfer := ledger.transfer(source)) is None:
        raise ValueError(Check.AUTHORITY.explain("旧世代の発行を終了できない"))
    return transfer


def _issue(msg: _Message, week: datetime.date, source: wallet.Topology | None) -> ReviewReply | dict[str, Any]:
    group = msg.topology
    here = _id(payg_spending.default().host)
    ledger = wallet.Ledger(state_paths.state_dir(), here)
    if here != group.representative or (group.generation == 1 and not ledger.register(group, approved=True)):
        raise ValueError(Check.AUTHORITY.explain("共有財布の代表ではない"))
    if source and _pin(group) != group:
        data = _call(source.representative, _Message(op="handoff", topology=group, nonce=""))
        transfer = wallet.Transfer.model_validate_json(json.dumps(data))
        if transfer.source != source or not ledger.accept_transfer(
            transfer, expected=group, from_host=source.representative, approved=True
        ):
            raise ValueError(Check.AUTHORITY.explain("旧代表から財布を引き継げない"))
    active = ledger.unsettled(group)
    if active is None:
        raise ValueError(Check.AUTHORITY.explain("共有財布の発行は終了した"))
    _pin(group, install=True)
    observations, remaining = _collect(msg, week, ledger, active, group)
    if msg.op == "review":
        reviews = [(item.host, item.review) for item in observations if item.review]
        if len(reviews) != 1:
            raise ValueError(Check.AUTHORITY.explain("登録先で見直し要求を確認できない"))
        host, request = reviews[0]
        bound = request.model_copy(update={"owner": json.dumps([host, request.owner])})
        # 端末ごとの仕事や候補でなく、代表が照合した財布の状態で再利用を決める。 pyfltr: allow-comment
        facts = [
            week.isoformat(),
            [(item.host, item.budget, item.observed, item.confirmed, item.outside_holds) for item in observations],
            sorted((item.request.key, item.request.estimate) for item in remaining),
        ]
        result = ledger.review(group, bound, basis=hashlib.sha256(json.dumps(facts).encode()).hexdigest())
        reply: ReviewReply = {
            "topology": group.model_dump(mode="json"),
            "review": request.model_dump(mode="json"),
            "accepted": result is True,
            "reused": result.model_dump(mode="json") if isinstance(result, wallet.SharedDecision) else None,
        }
        return reply
    claims = [item.claim for item in observations if item.claim is not None]
    if len(claims) != 1:
        raise ValueError(Check.AUTHORITY.explain("登録先で発行要求を確認できない"))
    budget = min((item.budget for item in observations if item.budget is not None), default=None)
    prior = ledger.current_policy(group, week)
    floor = prior.other_confirmed if prior else None
    policy = wallet.Policy(
        week=week,
        revision=time.time_ns(),
        budget=budget,
        other_confirmed=max(floor or 0, sum(item.confirmed for item in observations)),
        valid_until=time.time() + payg_spending.POLICY_SECONDS,
    )
    if not ledger.record_policy(group, policy):
        raise ValueError("共有財布の予算を保存できない")
    issued = ledger.reserve(
        group,
        claims[0],
        approved=True,
        reachable=frozenset(item.host for item in observations),
        policy_revision=policy.revision,
        accounted_active=frozenset(remaining),
        observed=sum(item.observed for item in observations),
        outside_holds=sum(item.outside_holds for item in observations),
    )
    if issued is None:
        raise ValueError(Check.AUTHORITY.explain("共有財布の週予算から発行できない"))
    return issued.model_dump(mode="json")


def dispatch(payload: dict[str, Any]) -> PinReply | ReviewReply | dict[str, Any]:
    msg = _Message.model_validate_json(json.dumps(payload))
    engine = msg.topology.wallet.engine
    account = payg_budget.parse_account(config_resolution.resolve_mutable_setting(payg_budget.account_setting_key(engine)))
    budget = config_resolution.resolve_mutable_setting(payg_budget.budget_setting_key(engine))
    if not account or account != msg.topology.wallet.account or payg_budget.parse_budget(budget) == 0:
        raise ValueError(Check.AUTHORITY.explain("共有財布を許可していない"))
    hosts = _hosts()
    if msg.op == "pin":
        here = _id(payg_spending.default().host)
        if here not in msg.topology.members or not set(msg.topology.members).issubset({here, *_routes(hosts)}):
            raise ValueError(Check.AUTHORITY.explain("登録先を確認できない"))
        pinned = _pin(msg.topology)
        return PinReply(host=here, pin=pinned.model_dump(mode="json") if pinned else None)
    provider = config_resolution.resolve_mutable_setting("codex_payg_provider")
    own = payg_budget.check_payg_budget(
        engine,
        budget,
        codex_payg_provider=provider,
        account=account,
        now=datetime.datetime.now(datetime.UTC),
    )
    status = payg_peers.shared_status(own, hosts, refresh=True)
    base = _group(status)
    group = msg.topology
    if base.wallet != group.wallet or base.members != group.members:
        raise ValueError(Check.AUTHORITY.explain("共有財布の登録先が違う"))
    if msg.op == "inspect":
        pinned = _pin(group)
        if pinned and pinned != group and not _expansion(pinned, group):
            raise ValueError(Check.AUTHORITY.explain("共有財布の世代が違う"))
        if group.generation == 1 or _read_pin(group.representative, group) == group:
            _pin(group, install=True)
        elif msg.nonce:
            raise ValueError(Check.AUTHORITY.explain("代表交代を確認できない"))
        return _inspect(msg, own, provider).model_dump(mode="json")
    target, source = _plan(base)
    if target != group:
        raise ValueError(Check.AUTHORITY.explain("共有財布の世代が違う"))
    if msg.op == "handoff":
        return _handoff(msg, own.week_start.date(), source).model_dump(mode="json")
    return _issue(msg, own.week_start.date(), source)
