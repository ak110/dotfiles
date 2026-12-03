import type { EngineInterface, Register } from "claude-code";

import { runtimeNotices, sendRouteNotice, startNextTurn } from "./automated_message.ts";
import { register as registerCompactConversation } from "./compact_conversation.ts";
import { exitStatePath, register as registerSessionExit } from "./session_exit.ts";
import { register as registerUsageLimitResume } from "./usage_limit_resume.ts";
import { questionRoute, recoveryRoute, toolDescription } from "./send_to_user.tsx";
import { register as registerUIRequests } from "./ui_requests.tsx";
import { register as registerRuntimeRestart } from "./runtime_restart.ts";
import { register as registerAgentPanel } from "./agent_panel.ts";
import { register as registerRuntimeChanges, registerRecoveryTool, restoreRuntimeChange } from "./runtime_changes.ts";
import { isDelegated } from "./periodic_recheck.ts";

const SEND_TO_USER = "mcp__plugin_agent-toolkit_agents_server__send_to_user";
const GOAL_PROMPT = /^\s*<atk-auto\s(?:[^>]*\s)?kind="goal"/;

// hooks.jsonの`modules`は1つのプラグインにつき1つのhooks moduleだけを受け付け、照合条件の無い同じイベントのhookは
// 1回しか登録できないため、各機能の`session.start`の処理をここへまとめる。

async function isTerminalMain($: EngineInterface): Promise<boolean> {
  return (await $.session.surfaces()).includes("terminal") && !(await isDelegated($));
}

export const register: Register = (on) => {
  const usageLimitSession = { delegated: true, processLoop: false };
  // MCPはmodの無い会話にも同じツールを公開する。画面を持つmodが、その会話の説明だけを初期公開する。
  on("tool.describe", { tool: SEND_TO_USER }, async ($, e, next) => {
    const result = await next(e);
    if (!(await isTerminalMain($))) return result;
    return {
      ...result,
      description: toolDescription +
        recoveryRoute + questionRoute + "委譲先はこのツールを使わず委譲元へ返す。" + result.description,
      isDeferred: false,
    };
  });
  // Code Modeのツール探索はtool.describeの指定を返さないため、現在の入力にも添える。
  on("prompt.submit", async ($, e, next) => {
    const typed = e.origin.kind === "composer" && !e.text.trimStart().startsWith("<atk-auto");
    if (!(typed || GOAL_PROMPT.test(e.text)) || !(await isTerminalMain($))) return next(e);
    const listed = (await $.tool.list().catch(() => [])).some((tool) => tool.name === SEND_TO_USER);
    const key = { plugin: "agent-toolkit", key: "sendContractNotified" } as const;
    const route = listed ? "contract" : "search";
    if ((await $.state.get(key)).value === route) return next(e);
    const notice = sendRouteNotice({ tool: SEND_TO_USER, listed });
    const result = await next({ ...e, context: [...(e.context ?? []), notice] });
    await $.state.set(key, route).catch(() => undefined);
    return result;
  });
  on("session.start", async ($, e, next) => {
    usageLimitSession.delegated = await isDelegated($);
    usageLimitSession.processLoop = (await $.env.get("AGENT_TOOLKIT_PROCESS_LOOP_SESSION")) === "1";
    // 操作パネルはメイン会話だけへ、最初の発話より前に登録する。
    if (!(await isDelegated($))) {
      await $.command.register({ name: "atk", description: "担当への追送・effort変更・推定費用を表示する", immediate: true });
    }
    const result = await next(e);
    await restoreRuntimeChange($);
    // `atk agents-exit-session`の終了要求を受け付ける準備ができたことを示す印を書き、前の要求を消費済みにする。
    const sessionId = await $.session.id();
    const configured = await $.env.get("CLAUDE_CONFIG_DIR");
    const home = (await $.env.get("HOME")) || (await $.env.get("USERPROFILE"));
    const restart = exitStatePath(sessionId, configured, home, "restart");
    if (restart) {
      let waits: { id: string; command: string }[] | undefined;
      try {
        const record: unknown = JSON.parse(await $.fs.read(restart));
        if (record && typeof record === "object" && "phase" in record && record.phase === "pending" && "waits" in record && Array.isArray(record.waits) && record.waits.every((wait) => wait && typeof wait === "object" && typeof wait.id === "string" && typeof wait.command === "string")) waits = record.waits;
      } catch { /* 初回起動と未完の書込みは再開の証拠にしない。 */ }
      if (waits !== undefined && !usageLimitSession.delegated) {
        await $.fs.write(restart, JSON.stringify({ phase: "resumed", waits }));
        $.clock.after(0, async () => {
          await startNextTurn($, runtimeNotices.restarted({ waits, recordPath: restart }));
        });
      }
    }
    const marker = exitStatePath(sessionId, configured, home, "marker");
    const request = exitStatePath(sessionId, configured, home, "request");
    const recheck = exitStatePath(sessionId, configured, home, "recheck");
    if (recheck) await $.fs.write(recheck, "consumed");
    if (marker && request) {
      await $.fs.write(request, "consumed");
      await $.fs.write(marker, "ready");
    }
    if (!usageLimitSession.delegated && (await $.session.surfaces().catch(() => [])).length > 0) await registerRecoveryTool($);
    return result;
  });
  // 前ターンが中断して受渡しを消費できなかった場合も、新ターンへ判定を持ち越さない。
  on("turn.start", { turnId: /^/ }, async ($, e, next) => {
    if (e.agentId === undefined) {
      const configured = await $.env.get("CLAUDE_CONFIG_DIR");
      const home = (await $.env.get("HOME")) || (await $.env.get("USERPROFILE"));
      const path = exitStatePath(await $.session.id(), configured, home, "recheck");
      if (path) await $.fs.write(path, "consumed");
    }
    return next(e);
  });
  registerSessionExit(on);
  registerCompactConversation(on);
  registerUIRequests(on);
  registerUsageLimitResume(on, usageLimitSession);
  registerRuntimeRestart(on, usageLimitSession);
  registerAgentPanel(on);
  registerRuntimeChanges(on);
};
