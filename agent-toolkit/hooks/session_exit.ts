import type { EngineInterface, On, PromptOrigin } from "claude-code";
import { exitCancelledNotice } from "./automated_message.ts";

const SESSION_ID = /^[A-Za-z0-9_-]+$/;

function isAbsolute(path: string): boolean {
  return path.startsWith("/") || /^[A-Za-z]:[\\/]/.test(path);
}

export function exitStatePath(
  sessionId: string,
  configured: string | undefined,
  home: string | undefined,
  kind: "marker" | "request" | "rate-limit" | "server-error" | "compaction" | "ui-request" | "ui-response" | "restart",
  promptId?: string,
): string | undefined {
  if (!SESSION_ID.test(sessionId) || (promptId !== undefined && !SESSION_ID.test(promptId))) return undefined;
  let root: string | undefined;
  if (configured && isAbsolute(configured)) root = configured;
  else if (home && isAbsolute(home)) root = `${home}/.claude`;
  if (!root) return undefined;
  const shard = [...sessionId].reduce((sum, character) => sum + character.charCodeAt(0), 0) % 64;
  const directory = kind === "ui-request" || kind === "ui-response" ? `ui-requests/${shard.toString(16).padStart(2, "0")}/` : "";
  return `${root}/agent-toolkit-function-hooks/${directory}${kind}-${sessionId}${promptId === undefined ? "" : `.${promptId}`}.txt`;
}

async function statePath($: EngineInterface, sessionId: string, kind: "marker" | "request"): Promise<string | undefined> {
  const configured = await $.env.get("CLAUDE_CONFIG_DIR");
  const home = (await $.env.get("HOME")) || (await $.env.get("USERPROFILE"));
  return exitStatePath(sessionId, configured, home, kind);
}

function isMissing(error: unknown): boolean {
  if (error && typeof error === "object" && "code" in error && error.code === "ENOENT") return true;
  return String(error).includes("ENOENT");
}

export async function completionPath($: EngineInterface): Promise<string | undefined> {
  const launch = await $.env.get("AGENT_TOOLKIT_COMPLETION_LAUNCH_ID");
  if (!launch || !/^[0-9a-f]{32}$/.test(launch)) return undefined;
  const base = await statePath($, launch, "request");
  return base?.replace(/request-([^/]+)$/, "completion-exit-$1");
}

export async function cancelCompletion($: EngineInterface, path: string | undefined): Promise<void> {
  if (path && await $.fs.exists(path)) await $.fs.write(path, "{}");
}

let inputs = 0;
let inputsAtRequest: number | undefined;

// 表示は済んでいるので、終了の要求を書けなくても送達は成功のまま返す。 pyfltr: allow-comment(判断の理由)
export async function requestCompletionExit($: EngineInterface, sessionId: string): Promise<void> {
  inputsAtRequest = inputs;
  try {
    const path = await completionPath($);
    if (path) await $.fs.write(path, JSON.stringify({ status: "requested", session: sessionId }));
  } catch {
  }
}

async function completeAndExit(
  $: EngineInterface, sessionId: string, aborted: boolean, unchanged: () => boolean,
): Promise<void> {
  const path = await completionPath($);
  if (!path) return;
  try {
    const raw = await $.fs.read(path);
    const state = JSON.parse(raw);
    if (state?.session !== sessionId || !["requested", "approved"].includes(state.status)) return;
    const surfaces = await $.session.surfaces();
    const terminalOnly = surfaces.includes("terminal") && surfaces.every((surface) => surface === "terminal");
    // Stopの判定中に届いた入力の取り消しは、Stopが後から書く承認で消えるため、件数でも確かめる。 pyfltr: allow-comment(判断の理由)
    const interrupted = inputsAtRequest !== undefined && inputsAtRequest !== inputs;
    if (aborted || interrupted || state.status !== "approved" || !terminalOnly ||
        Object.keys((await $.state.get({ plugin: "agent-toolkit", key: "backgroundWaits" })).value ?? {}).length > 0 ||
        (await $.state.get({ plugin: "agent-toolkit", key: "compactRequested" })).value ||
        await $.fs.read(path) !== raw || !unchanged()) {
      await cancelCompletion($, path);
      return;
    }
    await $.fs.write(path, JSON.stringify({ ...state, status: "exiting" }));
    await $.command.run({ command: "exit" });
  } catch {
    await cancelCompletion($, path);
  }
}

// 人か別のセッションが、担当に扱わせるために送った入力。バックグラウンドの完了通知などを含めると、
// 終了を要求した無人のセッションが、通知のたびに終わらずに残る。 pyfltr: allow-comment(判断の理由)
const INPUT_ORIGINS: ReadonlySet<PromptOrigin["kind"]> = new Set([
  "composer", "bridge", "sdk", "peer", "peer-send-message", "projects-relay", "channel", "coordinator", "slack-ping",
]);

async function pendingExit($: EngineInterface): Promise<string | undefined> {
  const request = await statePath($, await $.session.id(), "request");
  if (!request) return undefined;
  try {
    return await $.fs.read(request) === "requested" ? request : undefined;
  } catch (error) {
    if (isMissing(error)) return undefined;
    throw error;
  }
}

export function register(on: On): void {
  let inputSequence = 0;
  let exitCancellations = 0;
  on("prompt.submit", { text: /^/ }, async ($, e, next) => {
    inputSequence++;
    await cancelCompletion($, await completionPath($));
    if (INPUT_ORIGINS.has(e.origin.kind)) {
      exitCancellations++;
      inputs++;
      try {
        const request = await pendingExit($);
        if (request) {
          await $.fs.write(request, "consumed");
          $.ui.toast(exitCancelledNotice);
        }
      } catch {
      }
    }
    return next(e);
  });
  on("turn.start", { turnId: /^/ }, async ($, e, next) => {
    if (e.agentId === undefined) {
      ++inputSequence;
      inputsAtRequest = undefined;
      await cancelCompletion($, await completionPath($));
    }
    return next(e);
  });
  on("turn.complete", async ($, e, next) => {
    const sequence = inputSequence;
    const cancellations = exitCancellations;
    const result = await next(e);
    if (e.agentId !== undefined) return result;
    const request = await pendingExit($);
    if (!request) {
      await completeAndExit($, await $.session.id(), e.isAborted, () => inputSequence === sequence);
      return result;
    }
    await $.fs.write(request, "consumed");
    if (e.isAborted || exitCancellations !== cancellations) $.ui.toast(exitCancelledNotice);
    else await $.command.run({ command: "exit" });
    return result;
  });
}
