import type { EngineInterface, On } from "claude-code";
import { runtimeNotices, startNextTurn, WarningDelivery } from "./automated_message.ts";

const SESSION_ID = /^[A-Za-z0-9_-]+$/;
const ROTATION_REQUEST = /^(rotation:[0-9a-f]{32}:waiting)(?::[0-9]+)?$/;
const ROTATION_EXIT_TIMEOUT_MS = 75_000;
// Stopの証拠の書き込みが完了イベントより遅れても拾えるよう、届かない時はこの時間の後に一度だけ照合し直す。 pyfltr: allow-comment
const STOP_EVIDENCE_GRACE_MS = 10_000;
const AWAITING_STOP = Symbol("awaiting-stop");
const LOCAL_WORK_REASON = "同じ会話のローカルのバックグラウンドタスクが残っているため、終了を待っている。完了通知を待つか、不要なタスクなら止める";
const MISSING_STOP_REASON = "この会話のStop hookが交代の判定（rotation-verdict）を書かなかった";
const SESSION_CRONS_REASON =
  "セッション限りの予約タスク（CronCreate・/loop）が残り、/exitが確認画面で止まる。" +
  "CronListで確かめ、旧版の定期再確認のタスク（本文の1行目が<atk-auto source=\"periodic-recheck\"）はCronDeleteで消し、" +
  "それ以外は残す理由を確かめて不要なら消す";

function isAbsolute(path: string): boolean {
  return path.startsWith("/") || /^[A-Za-z]:[\\/]/.test(path);
}

// 終了要求の状態ファイルのパスを、セッションIDと設定ディレクトリの環境変数の値から求める。
// `$`を受け取らない形で`register.ts`の`session.start`・`ui_requests.tsx`と共有する。
export function exitStatePath(
  sessionId: string,
  configured: string | undefined,
  home: string | undefined,
  kind: "marker" | "request" | "rotation-verdict" | "rate-limit" | "server-error" | "compaction" | "ui-request" | "ui-response" | "restart",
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

async function statePath($: EngineInterface, sessionId: string, kind: "marker" | "request" | "rotation-verdict"): Promise<string | undefined> {
  const configured = await $.env.get("CLAUDE_CONFIG_DIR");
  const home = (await $.env.get("HOME")) || (await $.env.get("USERPROFILE"));
  return exitStatePath(sessionId, configured, home, kind);
}

function isMissing(error: unknown): boolean {
  if (error && typeof error === "object" && "code" in error && error.code === "ENOENT") return true;
  return String(error).includes("ENOENT");
}

async function requestRotationExit(
  $: EngineInterface, request: string, content: string, sessionId: string,
  aborted: boolean, unchanged: () => boolean,
): Promise<string | null | undefined | typeof AWAITING_STOP> {
  if (!unchanged()) return undefined;
  if (aborted) {
    if (await $.fs.read(request) === content && unchanged()) await $.fs.write(request, "consumed");
    return undefined;
  }
  const verdict = await statePath($, sessionId, "rotation-verdict");
  if (!verdict) return undefined;
  let active = true;
  let stage = "Stopの証拠";
  const current = () => active && unchanged();
  const approved = async () => current() &&
    await $.fs.read(verdict) === content && await $.fs.read(request) === content && current();
  let timer: ReturnType<EngineInterface["clock"]["after"]> | undefined;
  const expired = new Promise<string>((resolve) => {
    timer = $.clock.after(ROTATION_EXIT_TIMEOUT_MS, () => {
      active = false;
      resolve(`${stage}の応答を確認できなかった（時間切れ）`);
    });
  });
  const checkAndExit = async (): Promise<string | null | undefined | typeof AWAITING_STOP> => {
    try {
      if (!await $.fs.exists(verdict)) return current() ? AWAITING_STOP : undefined;
      const snapshot = await $.fs.read(verdict);
      if (!current()) return undefined;
      if (snapshot === "unknown") return AWAITING_STOP;
      if (snapshot === `unknown:${content}`) {
        if (await $.fs.read(request) !== content || !current()) return undefined;
        return "Stopでローカル作業の一覧を確認できなかった。作業が残っていれば完了通知を待ち、残っていないことを確認する";
      }
      if (snapshot === `crons:${content}`) {
        if (await $.fs.read(request) !== content || !current()) return undefined;
        return SESSION_CRONS_REASON;
      }
      if (snapshot !== content) return AWAITING_STOP;
      stage = "Stopの証拠の再照合";
      if (!await approved()) return undefined;
      stage = "終了要求の記録";
      await $.fs.write(request, "consumed");
      if (!current()) return undefined;
      stage = "/exit";
      await $.command.run({ command: "exit" });
      return null;
    } catch (error) {
      return isMissing(error) || !current() ? undefined : String(error);
    }
  };
  try {
    const result = await Promise.race([checkAndExit(), expired]);
    return unchanged() ? result : undefined;
  } finally {
    active = false;
    timer?.cancel();
  }
}

async function completionPath($: EngineInterface): Promise<string | undefined> {
  const launch = await $.env.get("AGENT_TOOLKIT_COMPLETION_LAUNCH_ID");
  if (!launch || !/^[0-9a-f]{32}$/.test(launch)) return undefined;
  const base = await statePath($, launch, "request");
  return base?.replace(/request-([^/]+)$/, "completion-exit-$1");
}

async function cancelCompletion($: EngineInterface, path: string | undefined): Promise<void> {
  if (path && await $.fs.exists(path)) await $.fs.write(path, "{}");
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
    if (aborted || state.status !== "approved" || !terminalOnly ||
        Object.keys((await $.state.get({ plugin: "agent-toolkit", key: "backgroundWaits" })).value ?? {}).length > 0 ||
        await $.fs.read(path) !== raw || !unchanged()) {
      await cancelCompletion($, path);
      return;
    }
    // `/exit`は終了の完了前に戻るため、戻った後も`exiting`を残し、終了後のランチャーが報告を表示できるようにする。pyfltr: allow-comment
    // 終了しなかった場合は次の入力かターン開始で取り消す。pyfltr: allow-comment
    await $.fs.write(path, JSON.stringify({ ...state, status: "exiting" }));
    await $.command.run({ command: "exit" });
  } catch {
    await cancelCompletion($, path);
  }
}

export function register(on: On): void {
  let inputSequence = 0;
  let mainTurn: string | undefined;
  let rotationExitActive = false;
  const rotationWarnings = new WarningDelivery();
  const rotationToasts = new WarningDelivery();
  on("prompt.submit", { text: /^/ }, async ($, e, next) => {
    inputSequence++;
    if (e.origin.kind === "composer" && !e.text.trimStart().startsWith("<atk-auto") &&
        await $.env.get("AGENT_TOOLKIT_PROCESS_LOOP_SESSION") === "1") {
      const request = await statePath($, await $.session.id(), "request");
      if (request) {
        try {
          if (ROTATION_REQUEST.test(await $.fs.read(request))) await $.fs.write(request, "consumed");
        } catch (error) {
          if (!isMissing(error)) throw error;
        }
      }
    }
    await cancelCompletion($, await completionPath($));
    return next(e);
  });
  on("turn.start", { turnId: /^/ }, async ($, e, next) => {
    if (e.agentId === undefined) {
      const sequence = ++inputSequence;
      mainTurn = e.turnId;
      if (await $.env.get("AGENT_TOOLKIT_PROCESS_LOOP_SESSION") === "1") {
        const sessionId = await $.session.id();
        const request = await statePath($, sessionId, "request");
        if (request) {
          try {
            const current = await $.fs.read(request);
            const rotation = ROTATION_REQUEST.exec(current);
            if (rotation && await $.fs.read(request) === current && inputSequence === sequence) {
              // Stopの遅着と新しいターンを区別するため、同じ交代要求でも承認に使う値を更新する。 pyfltr: allow-comment
              await $.fs.write(request, `${rotation[1]}:${sequence}`);
            }
          } catch (error) {
            if (!isMissing(error)) throw error;
          }
        }
      }
      await cancelCompletion($, await completionPath($));
    }
    return next(e);
  });
  on("turn.complete", async ($, e, next) => {
    const sequence = inputSequence;
    const result = await next(e);
    if (e.agentId !== undefined) return result;
    const sessionId = await $.session.id();
    const request = await statePath($, sessionId, "request");
    if (!request) return result;
    let content: string;
    try {
      content = await $.fs.read(request);
    } catch (error) {
      if (isMissing(error)) content = "consumed";
      else throw error;
    }
    if (ROTATION_REQUEST.test(content)) {
      if (rotationExitActive || (mainTurn !== undefined && mainTurn !== e.turnId)) return result;
      const unchanged = () => inputSequence === sequence;
      const report = async (error: string | null) => {
        const model = rotationWarnings.reserve(sessionId, error === null ? null : runtimeNotices.rotationDeferred({ error }));
        const toast = rotationToasts.reserve(sessionId, error);
        await toast?.deliver((text) => $.ui.toast(`巡回の自動交代を保留: ${text.slice(0, 300)}。理由を解消し、同じ会話で atk agents-exit-session を再実行してください。`)).catch(() => undefined);
        if (model) $.clock.after(0, async () => { await model.deliver((text) => startNextTurn($, text)).catch(() => undefined); });
      };
      rotationExitActive = true;
      let outcome: Awaited<ReturnType<typeof requestRotationExit>>;
      try {
        outcome = await requestRotationExit($, request, content, sessionId, e.isAborted, unchanged);
      } finally {
        rotationExitActive = false;
      }
      if (outcome === AWAITING_STOP) {
        // 判定が届かないまま、またはバックグラウンドタスクを待つまま次の入力も無い場合に、交代が黙って止まらないよう一度だけ照合し直して理由を示す。 pyfltr: allow-comment
        $.clock.after(STOP_EVIDENCE_GRACE_MS, async () => {
          if (rotationExitActive || !unchanged()) return;
          rotationExitActive = true;
          try {
            const retry = await requestRotationExit($, request, content, sessionId, false, unchanged);
            if (retry !== AWAITING_STOP) {
              if (retry !== undefined) await report(retry);
              return;
            }
            const verdict = await statePath($, sessionId, "rotation-verdict");
            const snapshot = verdict && await $.fs.exists(verdict) ? await $.fs.read(verdict).catch(() => undefined) : undefined;
            if (!unchanged() || await $.fs.read(request).catch(() => undefined) !== content) return;
            await report(snapshot === "unknown" ? LOCAL_WORK_REASON : MISSING_STOP_REASON);
          } finally {
            rotationExitActive = false;
          }
        });
      } else if (outcome !== undefined) {
        await report(outcome);
      }
      return result;
    }
    if (content !== "requested") {
      await completeAndExit($, sessionId, e.isAborted, () => inputSequence === sequence);
      return result;
    }
    await $.fs.write(request, "consumed");
    await $.command.run({ command: "exit" });
    return result;
  });
}
