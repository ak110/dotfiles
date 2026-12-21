import type { EngineInterface, On } from "claude-code";
import { deliverRecordedTurn, runtimeNotices, WarningDelivery } from "./automated_message.ts";
import type { RuntimeChange, RuntimeChangeNotification, RuntimeChangeResult } from "./state.d.ts";

const key = { plugin: "agent-toolkit", key: "runtimeChange" } as const;
const recoveryTool = "reconnect_mcp";
const deadlineMs = 60_000;
const updating = new Set<string>();
const activeTurns = new Map<string, string>();
const resultDeliveries = new WarningDelivery();
const uncertaintyNotices = new WarningDelivery();

export async function reserveRuntimeChange(
  $: EngineInterface, id: string, targets: string[], ackFile?: string,
): Promise<number | undefined> {
  const session = await $.session.id();
  if (updating.has(session)) return;
  updating.add(session);
  try {
    const held = (await $.state.get(key)).value;
    if (held?.phase === "running" || (held?.phase === "pending" &&
        (held.applyBy > Date.now() ||
          (held.ackFile === undefined && held.turnId !== undefined && held.turnId === activeTurns.get(session))))) return;
    const applyBy = Date.now() + deadlineMs;
    const turnId = activeTurns.get(session);
    await $.state.set(key, { id, targets, applyBy, ackFile, turnId, phase: "pending", results: [] });
    if (turnId === undefined) {
      const waitUntil = Math.min(applyBy, Date.now() + 10_000);
      $.clock.after(200, () => apply($, { idleId: id, waitUntil }));
    } else if (ackFile !== undefined) {
      $.clock.after(200, () => retainReceipt($, session, id, applyBy));
    }
    return applyBy;
  } finally { updating.delete(session); }
}

async function collected($: EngineInterface, change: RuntimeChange): Promise<boolean> {
  if (change.ackFile === undefined) return true;
  try {
    const receipt = JSON.parse(await $.fs.read(change.ackFile));
    return receipt?.id === change.id && receipt.collected === true;
  } catch { return false; }
}

async function retainReceipt($: EngineInterface, session: string, id: string, applyBy: number): Promise<void> {
  if (Date.now() >= applyBy) return;
  if (!updating.has(session)) {
    updating.add(session);
    try {
      const held = (await $.state.get(key)).value;
      if (held?.phase !== "pending" || held.id !== id || held.ackFile === undefined) return;
      if (await collected($, held)) {
        // 回収済みの応答ファイルが消えても、同じターンの終了まで予約を保つ。 pyfltr: allow-comment
        await $.state.set(key, { ...held, ackFile: undefined });
        return;
      }
    } finally { updating.delete(session); }
  }
  $.clock.after(200, () => retainReceipt($, session, id, applyBy));
}

async function finish($: EngineInterface, change: RuntimeChange): Promise<void> {
  const complete: RuntimeChange = { ...change, phase: "done", notification: "ready" };
  await $.state.set(key, complete);
  await notify($, complete);
}

async function notify($: EngineInterface, change: RuntimeChange): Promise<void> {
  const session = await $.session.id();
  const reservation = resultDeliveries.reserve(session, change.id);
  await reservation?.deliver(async () => {
    await deliverRecordedTurn($, runtimeNotices.changed({ results: changeResults(change) }),
      () => advanceNotification($, session, change.id, "ready", "submitting"),
      async () => { await advanceNotification($, session, change.id, "submitting", "ready"); },
      async () => { await advanceNotification($, session, change.id, "submitting", undefined); },
      () => showUncertainChange($, change, session));
  });
}

async function showUncertainChange($: EngineInterface, change: RuntimeChange, session: string): Promise<void> {
  const reservation = uncertaintyNotices.reserve(session, change.id);
  await reservation?.deliver(() => $.ui.log(runtimeNotices.changeUncertain(changeResults(change))));
}

function changeResults(change: RuntimeChange) {
  const unanswered = change.targets.filter((target) => !change.results.some((result) => result.target === target));
  return { results: change.results, unanswered };
}

async function advanceNotification(
  $: EngineInterface, session: string, id: string, from: RuntimeChangeNotification | undefined, to: RuntimeChangeNotification | undefined,
): Promise<boolean> {
  if (updating.has(session)) throw new Error("反映記録を更新中");
  updating.add(session);
  try {
    const held = (await $.state.get(key)).value;
    if (held?.id !== id || held.phase !== "done" || held.notification !== from) return false;
    await $.state.set(key, { ...held, notification: to });
    return true;
  } finally { updating.delete(session); }
}

async function apply(
  $: EngineInterface,
  boundary: { idleId?: string; turnId?: string; canceled?: boolean; waitUntil?: number },
): Promise<void> {
  const { idleId, turnId, canceled, waitUntil = 0 } = boundary;
  const session = await $.session.id();
  if (updating.has(session)) {
    $.clock.after(200, () => apply($, boundary));
    return;
  }
  updating.add(session);
  let change: Extract<RuntimeChange, { phase: "running" }>;
  try {
    const held = (await $.state.get(key)).value;
    if (held?.phase !== "pending" || held.turnId !== turnId) return;
    if (idleId !== undefined && (held.id !== idleId || activeTurns.has(session))) return;
    if (canceled) {
      await $.state.set(key, { ...held, phase: "done" });
      return;
    }
    if (!(await collected($, held))) {
      if (idleId !== undefined && Date.now() < waitUntil) $.clock.after(200, () => apply($, { idleId, waitUntil }));
      return;
    }
    if (turnId === undefined && !(held.applyBy > Date.now())) {
      const complete: RuntimeChange = { ...held, phase: "done", notification: "ready" };
      await $.state.set(key, complete);
      $.clock.after(0, () => notify($, complete));
      return;
    }
    change = { ...held, phase: "running", applyBy: turnId === undefined ? held.applyBy : Date.now() + deadlineMs };
    await $.state.set(key, change);
  } finally { updating.delete(session); }
  $.clock.after(0, async () => {
    // 再読込はこのモジュールも置き換えるため、MCP再接続の応答を先に保存する。 pyfltr: allow-comment
    const targets = ["agents_server", "plugins"].filter((target) => change.targets.includes(target));
    for (const target of targets) {
      if (Date.now() >= change.applyBy) break;
      let outcome: RuntimeChangeResult;
      try {
        outcome = { target, ...(target === "plugins"
          ? await $.command.run({ command: "reload-plugins", args: "--force" })
          : await $.command.run({ command: "mcp", args: `reconnect plugin:agent-toolkit:${target}` })) };
      } catch (error) { outcome = { target, error: String(error) }; }
      const current = (await $.state.get(key)).value;
      if (current?.id !== change.id || current.phase !== "running") return;
      change.results = [...change.results, outcome];
      await $.state.set(key, change);
    }
    await finish($, change);
  });
}

export async function restoreRuntimeChange($: EngineInterface): Promise<void> {
  const held = (await $.state.get(key)).value;
  if (held?.phase === "running") {
    // 以前のモジュールが着手した操作の成否は、未応答なら判定しない。 pyfltr: allow-comment
    const complete: RuntimeChange = { ...held, phase: "done", notification: "ready" };
    await $.state.set(key, complete);
    $.clock.after(0, () => notify($, complete));
  } else if (held?.phase === "done" && held.notification === "ready") {
    $.clock.after(0, () => notify($, held));
  } else if (held?.phase === "done" && held.notification === "submitting") {
    await showUncertainChange($, held, await $.session.id());
  }
}

export async function registerRecoveryTool($: EngineInterface): Promise<void> {
  await $.tool.register({
    name: recoveryTool,
    description: "失敗したagents_serverへの接続を、このClaude Codeの対話セッションで復旧する。okは予約の受付で、次のモデル呼出しの境界でターンを区切って再接続し、結果を同じセッションへ届ける。受理されたら他の作業を始めず、結果が届いてから作業へ戻る。",
    inputSchema: { type: "object", properties: { server: { type: "string", enum: ["agents_server"] } }, required: ["server"], additionalProperties: false },
  });
}

export function register(on: On): void {
  let abortingTurn: string | undefined;
  on("tool.call", { tool: "mcp__agent-toolkit__reconnect_mcp" }, async ($, e) => {
    if (e.agentId !== undefined) return { deny: "メインのセッションで再接続を予約する。" };
    if (e.server !== "agents_server") return { deny: "agents_serverを指定する。" };
    const applyBy = await reserveRuntimeChange($, e.tool_use_id, [e.server]);
    return { result: applyBy ? JSON.stringify({ ok: true, applyBy }) : "未完了の反映予約がある。" };
  });
  on("turn.start", { turnId: /.+/ }, async ($, e, next) => {
    if (e.agentId === undefined) activeTurns.set(await $.session.id(), e.turnId);
    return next(e);
  });
  on("turn.step", { turnId: /.+/ }, async function* ($, e, next) {
    if (e.agentId === undefined && e.index > 0 && abortingTurn !== e.turnId) {
      const held = (await $.state.get(key)).value;
      // ターンを終えない会話（巡回のオーケストレーターなど）では turn.complete が来ないため、次のモデル呼出しの境界で区切って反映する。 pyfltr: allow-comment
      // 受付期限を過ぎても同じターンの予約は残るため、期限で区切りを止めない。 pyfltr: allow-comment
      if (held?.phase === "pending" && held.turnId === e.turnId && await collected($, held)) {
        abortingTurn = e.turnId;
        try { await $.turn.abort({ turnId: e.turnId }); }
        catch { abortingTurn = undefined; }
      }
    }
    yield* next(e);
  });
  on("turn.complete", { turnId: /.+/ }, async ($, e, next) => {
    const result = await next(e);
    if (e.agentId !== undefined) return result;
    const session = await $.session.id();
    if (activeTurns.get(session) === e.turnId) activeTurns.delete(session);
    const canceled = e.isAborted && abortingTurn !== e.turnId;
    if (abortingTurn === e.turnId) abortingTurn = undefined;
    await apply($, { turnId: e.turnId, canceled });
    return result;
  });
}
