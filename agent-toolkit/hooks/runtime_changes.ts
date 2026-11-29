import type { EngineInterface, On } from "claude-code";
import { automatedMessage, startNextTurn } from "./automated_message.ts";
import type { RuntimeChange } from "./state.d.ts";

const key = { plugin: "agent-toolkit", key: "runtimeChange" } as const;
const recoveryTool = "reconnect_mcp";
const deadlineMs = 60_000;
const updating = new Set<string>();
const activeTurns = new Map<string, string>();

export async function reserveRuntimeChange(
  $: EngineInterface, id: string, targets: string[], ackFile?: string,
): Promise<number | undefined> {
  const session = await $.session.id();
  if (updating.has(session)) return;
  updating.add(session);
  try {
    const held = (await $.state.get(key)).value;
    if (held?.phase === "running" || (held?.phase === "pending" && held.applyBy > Date.now())) return;
    const applyBy = Date.now() + deadlineMs;
    const turnId = activeTurns.get(session);
    await $.state.set(key, { id, targets, applyBy, ackFile, turnId, phase: "pending", results: [] });
    if (turnId === undefined) {
      const waitUntil = Math.min(applyBy, Date.now() + 10_000);
      $.clock.after(200, () => apply($, { idleId: id, waitUntil }));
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

async function finish($: EngineInterface, change: RuntimeChange): Promise<void> {
  await $.state.set(key, { ...change, phase: "done" });
  await notify($, change);
}

async function notify($: EngineInterface, change: RuntimeChange): Promise<void> {
  const unanswered = change.targets.filter((target) => !change.results.some((result) => result.target === target));
  await startNextTurn($, automatedMessage("runtime-changes", "notice",
    "反映操作の結果。応答本文から成功・失敗を区別し、未確認の対象は状態を確認してから再実行する。保持した作業と子の結果回収を続ける。\n" +
    JSON.stringify({ results: change.results, unanswered }).replaceAll("<", "\\u003c")));
}

async function apply(
  $: EngineInterface,
  { idleId, turnId, canceled, waitUntil = 0 }: { idleId?: string; turnId?: string; canceled?: boolean; waitUntil?: number },
): Promise<void> {
  const session = await $.session.id();
  if (updating.has(session)) return;
  updating.add(session);
  let change: RuntimeChange;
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
    if (!(held.applyBy > Date.now())) {
      await $.state.set(key, { ...held, phase: "done" });
      $.clock.after(0, () => notify($, held));
      return;
    }
    change = { ...held, phase: "running" };
    await $.state.set(key, change);
  } finally { updating.delete(session); }
  $.clock.after(0, async () => {
    // 再読込はこのモジュールも置き換えるため、MCP再接続の応答を先に保存する。 pyfltr: allow-comment
    const targets = [...change.targets.filter((target) => target !== "plugins"), ...change.targets.filter((target) => target === "plugins")];
    for (const target of targets) {
      if (Date.now() >= change.applyBy) break;
      let outcome: RuntimeChange["results"][number];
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
    await $.state.set(key, { ...held, phase: "done" });
    $.clock.after(0, () => notify($, held));
  }
}

export async function registerRecoveryTool($: EngineInterface): Promise<void> {
  await $.tool.register({
    name: recoveryTool,
    description: "失敗したagents_serverまたはpyfltrへの接続を、このClaude Codeの対話会話で復旧する。受理されたら他の作業を始めず速やかにターンを終える。結果が届いてから作業へ戻る。",
    inputSchema: { type: "object", properties: { server: { type: "string", enum: ["agents_server", "pyfltr"] } }, required: ["server"], additionalProperties: false },
  });
}

export function register(on: On): void {
  let abortingTurn: string | undefined;
  on("tool.call", { tool: "mcp__agent-toolkit__reconnect_mcp" }, async ($, e) => {
    if (e.agentId !== undefined) return { deny: "メイン会話で再接続を予約する。" };
    if (e.server !== "agents_server" && e.server !== "pyfltr") return { deny: "agents_serverかpyfltrを指定する。" };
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
      if (held?.phase === "pending" && held.turnId === e.turnId && held.applyBy > Date.now() &&
          await collected($, held)) {
        // 次のモデル呼出しの境界では前のツール群が終了している。回収前のファイル要求は中断しない。 pyfltr: allow-comment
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
