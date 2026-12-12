from __future__ import annotations

import asyncio
import sqlite3
import time
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_toolkit._agents_server import codex_providers, codex_quota, codex_rpc, service_io
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._common import usage_allocation, usage_observation, usage_settings

# pylint: disable=protected-access

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("agents_server_isolation")]


async def _ignore(_event: Any) -> None:
    pass


class _Peer(codex_rpc.JsonRpcProcess):
    async def start(self) -> None:
        self.process = cast("asyncio.subprocess.Process", SimpleNamespace(pid=1))

    async def close(self) -> list[str]:
        return []


@pytest.mark.parametrize("route", ["direct", "broker", "adopted"])
@pytest.mark.parametrize(
    "scenario",
    [
        "matched",
        "unknown",
        "unknown:prev",
        " ",
        "missing-workspace",
        "missing-account",
        "conflict",
        "api",
        "other",
        "older",
        "reversed",
        "prior-generation",
        "before-commit",
        "commit-first",
    ],
)
async def test_origin_controls_allocation_commit(route: str, scenario: str, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _Peer(_ignore, _ignore)

    def factory(*callbacks: Any) -> _Peer:
        nonlocal raw
        raw = _Peer(*callbacks)
        return raw

    client: Any = raw
    if route != "direct":
        runtime = service_io.Runtime("origin", {"generation": "origin"}, ResourceBroker("origin"))
        client = service_io.CodexResource.create(runtime, factory, _ignore, _ignore, _ignore)
        await client.start()
        if route == "adopted":
            client = service_io.CodexResource.attach(runtime, await client.detach(), _ignore, _ignore, _ignore)

    now = time.time()
    identity = scenario if scenario in {"unknown", "unknown:prev", " "} else "known"
    auth: dict[str, Any] = {
        "account": {"type": "apiKey" if scenario == "api" else "chatgpt", "planType": "pro", "email": "known@example.invalid"},
        "workspaceRouting": {"chatgptAccountId": identity},
    }
    quota: dict[str, Any] = {
        "accountId": "different" if scenario == "other" else identity,
        "rateLimits": {
            "limitId": "codex",
            "secondary": {"usedPercent": 8, "windowDurationMins": 10080, "resetsAt": int(now) + 500},
        },
    }
    if scenario == "missing-workspace":
        del auth["workspaceRouting"]
    if scenario == "missing-account":
        del quota["accountId"]
    if scenario == "conflict":
        quota["workspaceRouting"] = {"chatgptAccountId": "different"}

    def pos(seq: int) -> codex_quota.Position:
        return codex_quota.Position(0, seq, now - 10 + seq)

    account = codex_quota.Read(auth, pos(1), pos(2))
    limits = codex_quota.Read(quota, pos(0 if scenario == "reversed" else 3), pos(4))
    usage_settings.record_metadata("codex", {"account": "known", "contract": "pro"})
    root = usage_observation.state_dir()
    store = usage_allocation.Store(root, f"local:{usage_settings.context_id()}")
    old = usage_allocation.Observation(engine="codex", account="known", observed_at=now if scenario == "older" else now - 60)
    assert store.record_inputs(store.snapshot().revisions, permissions=(), observations=(old,))
    claim = store.claim(ttl=60)
    assert claim
    before = store.snapshot()
    loop = asyncio.get_running_loop()
    changes = []
    transactions = []
    connect = sqlite3.connect

    def switch():
        return raw._dispatch_stdout_line(b'{"method":"account/updated","params":{}}')

    write = usage_allocation._write

    def write_then_switch(db: sqlite3.Connection, *args: Any) -> None:
        write(db, *args)
        if scenario == "before-commit":
            assert db.in_transaction
            changes.append(asyncio.run_coroutine_threadsafe(switch(), loop))
            changes[-1].result(timeout=3)

    def trace(sql: str) -> None:
        if sql in {"COMMIT", "ROLLBACK"}:
            transactions.append((sql, raw.quota_generation, raw._quota_commit.locked()))
            if scenario == "commit-first" and sql == "COMMIT":
                changes.append(asyncio.run_coroutine_threadsafe(switch(), loop))

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(trace)
        return db

    try:
        if scenario == "prior-generation":
            await switch()
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", traced)
            patch.setattr(usage_allocation, "_write", write_then_switch)
            await codex_providers.record_allocation(client, account, limits)
        for change in changes:
            await asyncio.wrap_future(change)
        after = store.snapshot()
        if scenario in {"matched", "commit-first"}:
            assert transactions == [("COMMIT", 0, True)]
            assert after.revisions.observation == before.revisions.observation + 1
            assert after.revisions.permission == before.revisions.permission
            (row,) = after.observations
            assert row.account == "known" and row.windows and row.windows[0].used_percent == 8
            assert raw.quota_generation == int(scenario == "commit-first")
        else:
            if scenario == "before-commit":
                assert transactions == [("ROLLBACK", 1, True)]
            assert after == before
            assert store.commit(claim, usage_allocation.Decision(reason="既存", next_review_at=now + 120))
    finally:
        await client.close()


async def test_granted_right_adds_stock_without_changing_the_windows() -> None:
    """権利の付与だけを観測した時は在庫だけが増え、利用率と解除時刻は前の観測のまま。  pyfltr: allow-comment

    在庫を応答に含まない観測は、在庫0ではなく未取得として残す。
    """
    client = _Peer(_ignore, _ignore)
    now = time.time()
    auth = {"account": {"type": "chatgpt", "planType": "business"}, "workspaceRouting": {"chatgptAccountId": "known"}}
    window = {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": int(now) + 86400}
    store = usage_allocation.Store(usage_observation.state_dir(), f"local:{usage_settings.context_id()}")
    assert store.record_inputs(store.snapshot().revisions, permissions=(), observations=())

    async def observe(seq: int, inventory: dict[str, Any] | None) -> usage_allocation.Observation:
        def pos(step: int) -> codex_quota.Position:
            return codex_quota.Position(0, seq * 10 + step, now - 30 + seq * 10 + step)

        quota: dict[str, Any] = {"accountId": "known", "rateLimits": {"limitId": "codex", "secondary": window}}
        if inventory is not None:
            quota["rateLimitResetCredits"] = inventory
        await codex_providers.record_allocation(
            client, codex_quota.Read(auth, pos(1), pos(2)), codex_quota.Read(quota, pos(3), pos(4))
        )
        (row,) = store.snapshot().observations
        return row

    unknown = await observe(0, None)
    assert unknown.reset_count is None and unknown.reset_rights is None
    expiring = {"id": "r1", "status": "available", "resetType": "codexRateLimits", "expiresAt": int(now) + 3600}
    before = await observe(1, {"availableCount": 1, "credits": [expiring]})
    granted = {"id": "r2", "status": "available", "resetType": "codexRateLimits", "expiresAt": None}
    used = {"id": "r0", "status": "redeemed", "resetType": "codexRateLimits"}
    after = await observe(2, {"availableCount": 2, "credits": [expiring, granted, used]})
    assert (before.reset_count, after.reset_count) == (1, 2)
    assert [(right.reference, right.expires_at) for right in after.reset_rights or ()] == [
        ("r1", float(expiring["expiresAt"])),
        ("r2", None),
    ]
    assert before.windows is not None and after.windows is not None
    assert [(w.used_percent, w.resets_at) for w in after.windows] == [(w.used_percent, w.resets_at) for w in before.windows]
