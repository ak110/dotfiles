import type { EngineInterface, Register } from "claude-code";

import { sendRouteNotice } from "./automated_message.ts";
import { register as registerCompactConversation } from "./compact_conversation.ts";
import { register as registerRedactSecrets } from "./redact_secrets.ts";
import { exitStatePath, register as registerSessionExit } from "./session_exit.ts";
import { register as registerUsageLimitResume } from "./usage_limit_resume.ts";
import { questionRoute, recoveryRoute, toolDescription } from "./send_to_user.tsx";
import { register as registerUIRequests } from "./ui_requests.tsx";
import { register as registerRuntimeRestart, restoreRuntimeRestart } from "./runtime_restart.ts";
import { register as registerAgentPanel } from "./agent_panel.ts";
import { register as registerRuntimeChanges, registerRecoveryTool, restoreRuntimeChange } from "./runtime_changes.ts";

const SEND_TO_USER = "mcp__plugin_agent-toolkit_agents_server__send_to_user";
const GOAL_PROMPT = /^\s*<atk-auto\s(?:[^>]*\s)?kind="goal"/;

// hooks.jsonの`modules`は1つのプラグインにつき1つのhooks moduleだけを受け付け、照合条件の無い同じイベントのhookは
// 1回しか登録できないため、各機能の`session.start`の処理をここへまとめる。 pyfltr: allow-comment(外部制約)

export async function isDelegated($: EngineInterface): Promise<boolean> {
  return (await $.env.get("AGENT_TOOLKIT_DELEGATED_SESSION")) === "1" || Boolean(await $.env.get("AGENT_TOOLKIT_OWNER_SESSION"));
}

async function isTerminalMain($: EngineInterface): Promise<boolean> {
  return (await $.session.surfaces()).includes("terminal") && !(await isDelegated($));
}

export const register: Register = (on) => {
  const usageLimitSession = { delegated: true };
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
    if (!(await isDelegated($))) {
      await $.command.register({ name: "atk", description: "担当への追送・effort変更・推定費用を表示する", immediate: true });
    }
    const result = await next(e);
    await restoreRuntimeChange($);
    const sessionId = await $.session.id();
    const configured = await $.env.get("CLAUDE_CONFIG_DIR");
    const home = (await $.env.get("HOME")) || (await $.env.get("USERPROFILE"));
    const restart = exitStatePath(sessionId, configured, home, "restart");
    if (restart && !usageLimitSession.delegated) await restoreRuntimeRestart($, restart);
    const marker = exitStatePath(sessionId, configured, home, "marker");
    const request = exitStatePath(sessionId, configured, home, "request");
    if (marker && request) {
      await $.fs.write(request, "consumed");
      await $.fs.write(marker, "ready");
    }
    if (!usageLimitSession.delegated && (await $.session.surfaces().catch(() => [])).length > 0) await registerRecoveryTool($);
    return result;
  });
  registerRedactSecrets(on);
  registerSessionExit(on);
  registerCompactConversation(on);
  registerUIRequests(on);
  registerUsageLimitResume(on, usageLimitSession);
  registerRuntimeRestart(on, usageLimitSession);
  registerAgentPanel(on);
  registerRuntimeChanges(on);
};
