import type { EngineInterface, On } from "claude-code";
import { deliverRecordedTurn, runtimeNotices, WarningDelivery } from "./automated_message.ts";
import { exitStatePath } from "./session_exit.ts";
import { pluginLaunchCommand } from "./plugin_launch.ts";

type RestartRecord = {
  phase: "pending" | "submitting" | "resumed";
  waits: { id: string; command: string }[];
  operationId?: string;
};
const resumeDeliveries = new WarningDelivery();
const uncertaintyNotices = new WarningDelivery();
const fileUpdates = new Map<string, Promise<unknown>>();

async function updateRecord<T>(path: string, operation: () => Promise<T>): Promise<T> {
  const prior = fileUpdates.get(path);
  const updated = (prior ?? Promise.resolve()).catch(() => undefined).then(operation);
  fileUpdates.set(path, updated);
  try { return await updated; }
  finally { if (fileUpdates.get(path) === updated) fileUpdates.delete(path); }
}

async function replaceRecord($: EngineInterface, path: string, expected: string, record: RestartRecord): Promise<boolean> {
  return updateRecord(path, async () => {
    if (await $.fs.read(path) !== expected) return false;
    await $.fs.write(path, JSON.stringify(record));
    return true;
  });
}

function validRestart(record: unknown): record is RestartRecord {
  if (!record || typeof record !== "object" || !("phase" in record) || !("waits" in record)) return false;
  if (record.phase !== "pending" && record.phase !== "submitting" && record.phase !== "resumed") return false;
  if ("operationId" in record && typeof record.operationId !== "string") return false;
  return Array.isArray(record.waits) && record.waits.every((wait) =>
    wait && typeof wait === "object" && typeof wait.id === "string" && typeof wait.command === "string");
}

export async function restoreRuntimeRestart($: EngineInterface, path: string): Promise<void> {
  let contents: string;
  let record: unknown;
  try {
    contents = await $.fs.read(path);
    record = JSON.parse(contents);
  } catch { return; }
  if (!validRestart(record) || record.phase === "resumed") return;
  const showUncertain = async (attempt: string) => {
    const reservation = uncertaintyNotices.reserve(path, attempt);
    await reservation?.deliver(() => $.ui.log(runtimeNotices.restartUncertain(path)));
  };
  // 送信中のまま残った予約はホストが受理したか分からないため、自動の続行を再送せず記録の所在だけを示す。 pyfltr: allow-comment
  if (record.phase === "submitting") {
    await showUncertain(contents);
    return;
  }
  const submitting: RestartRecord = { ...record, phase: "submitting" };
  const inFlight = JSON.stringify(submitting);
  const complete: RestartRecord = { ...record, phase: "resumed" };
  const text = runtimeNotices.restarted({ waits: record.waits, recordPath: path });
  $.clock.after(0, async () => {
    const reservation = resumeDeliveries.reserve(path, contents);
    await reservation?.deliver(() => deliverRecordedTurn($, text,
      () => replaceRecord($, path, contents, submitting),
      async () => { await replaceRecord($, path, inFlight, record); },
      async () => { await replaceRecord($, path, inFlight, complete); },
      () => showUncertain(inFlight)));
  });
}

export function register(on: On, session: { delegated: boolean }): void {
  on("command.run", { command: /^(restart|update)$/ }, async ($, e, next) => {
    // ホストの自動実行制限を保ち、ユーザーの再起動だけを補助する。
    if (e.origin.kind !== "composer" || session.delegated) return next(e);
    const waits = (await $.state.get({ plugin: "agent-toolkit", key: "backgroundWaits" })).value ?? {};
    const stopped: { id: string; command: string }[] = [];
    const home = (await $.env.get("HOME")) || (await $.env.get("USERPROFILE"));
    const path = exitStatePath(await $.session.id(), await $.env.get("CLAUDE_CONFIG_DIR"), home, "restart");
    if (!path) return { text: "再開予約の保存先を解決できないため再起動していない。セッションIDとHOMEまたはUSERPROFILEの取得可否を、この診断とともにプラグイン管理者へ報告せよ。" };
    try {
      for (const wait of Object.values(waits)) {
        if (wait.replExpiresAt !== undefined) continue;
        const checked = await $.process.run(pluginLaunchCommand($.plugin.root, "agent_toolkit/atk.py", [
          "run-script", "wait-compaction-context", "--", "--session-id", await $.session.id(), `--command=${wait.command}`,
        ]), { timeoutMs: 30_000 });
        if (checked.exitCode !== 0 || checked.isStdoutTruncated || checked.isStderrTruncated) return { text: "背景待機の所有を確認できないため再起動していない。/tasksで背景待機を確認し、待機の終了後に同じ再起動コマンドを実行せよ。" };
        const context: unknown = JSON.parse(checked.stdout);
        // 一般背景Bashもeligibleになり得る。所有子を持つ単独atk agents waitだけがsessionsを返す。
        if (!context || typeof context !== "object" || !("eligible" in context) || context.eligible !== true ||
            !("sessions" in context) || !Array.isArray(context.sessions) || !context.sessions.length) continue;
        const input = { task_id: wait.id };
        if ((await $.tool.check({ tool: "TaskStop", input })).decision !== "allow") return { text: "背景待機の停止を許可されていないため再起動していない。停止の拒否を保持し、/tasksで待機の終了を確認してから同じ再起動コマンドを実行せよ。" };
        const outcome = await $.tool.call({ tool: "TaskStop", ...input });
        const result: unknown = outcome.result;
        if (outcome.deny !== undefined || outcome.isError === true || !result || typeof result !== "object" ||
            !("task_id" in result) || result.task_id !== wait.id || !("message" in result) || typeof result.message !== "string" ||
            !result.message.startsWith("Successfully stopped task")) return { text: "背景待機の終了を確認できないため再起動していない。停止済みの待機と残る待機を確認せよ。" };
        stopped.push({ id: wait.id, command: wait.command });
        delete waits[wait.id];
        await $.state.set({ plugin: "agent-toolkit", key: "backgroundWaits" }, waits);
      }
      const recorded = stopped.length > 0;
      const pending: RestartRecord = { phase: "pending", waits: stopped, operationId: recorded ? crypto.randomUUID() : undefined };
      const expected = JSON.stringify(pending);
      if (recorded) await updateRecord(path, () => $.fs.write(path, expected));
      const settleRestart = async (phase: "resumed" | "submitting"): Promise<string> => {
        if (!recorded) return "";
        const settled = await replaceRecord($, path, expected, { ...pending, phase }).catch(() => false);
        return settled ? "" : runtimeNotices.restartRecordNotUpdated(path);
      };
      let result;
      try {
        result = await next(e);
      } catch (error) {
        const existing = recorded ? `\n再開記録: ${JSON.stringify(path)}` : "";
        const diagnostic = await settleRestart("submitting");
        return { text: `再起動コマンドの成否を確認できない。セッションの状態を確認してから次の操作を選んでください。\n診断: ${String(error)}${existing}${diagnostic}` };
      }
      if ((result.exitCode !== undefined && result.exitCode !== 0) || /can't (?:restart|update)/i.test(result.text ?? "")) {
        const diagnostic = await settleRestart("resumed");
        if (diagnostic) return { ...result, text: (result.text ?? "") + diagnostic };
      }
      return result;
    } catch (error) {
      return { text: `再起動の準備を完了できないため再起動していない。${String(error)}。この診断と/tasksのバックグラウンドタスク一覧をプラグイン管理者へ報告せよ。` };
    }
  });
}
