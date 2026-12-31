import type { On } from "claude-code";
import { expect, mock, test } from "claude-code/testing";
import outputPolicy from "../agent_toolkit/_common/output-policy.ts";
import { placedMessage } from "./ui_requests.tsx";

function assertOutputPolicy(profile: keyof typeof outputPolicy.acceptance, text: string) {
  const check = outputPolicy.acceptance[profile];
  expect(text.length).toBeLessThan(check.max_chars + 1);
  for (const word of check.includes) expect(text).toContain(word);
  for (const word of check.excludes) expect(text).not.toContain(word);
}

function queue(on: On, session: string, id: string) {
  on("fs.list", () => ({ value: [{ name: `ui-request-${session}-${id}.txt`, kind: "file", size: 1, mtimeMs: 0, isLink: false }] }));
  on("fs.exists", () => ({ value: true }));
  on("session.id", () => ({ value: session }));
  on("turn.start", (_$, e) => ({ turnId: e.turnId }));
}

for (const interactive of [false, true]) {
  test(`対話画面の確認はsurfacesの実取得を返す: ${interactive}`, async ($, on) => {
    mock.env(on, { HOME: "/home/tester" });
    const clock = mock.clock(on);
    const id = "1".repeat(32);
    queue(on, "interactive-main", id);
    on("session.surfaces", () => ({ value: interactive ? ["terminal"] : [] }));
    on("session.version", () => ({ value: { version: "2.1.325" } }));
    on("settings.read", (_$, e) => ({ value: e.source === "flag" ? {} : { autoMode: { soft_deny: ["Soft: requires consent"], hard_deny: ["Hard: blocked"] } } }));
    on("fs.read", () => ({ value: JSON.stringify({ id, operation: "interactive_available", input: {}, expires: 99999999999 }) }));
    const replies: string[] = [];
    on("fs.write", (_$, e) => { replies.push(e.text); return { value: undefined }; });
    await $.turn.start({ text: "画面確認", turnId: "interactive-turn" });
    await clock.advance(100);
    const response = JSON.parse(replies.at(-1) ?? "{}");
    expect(response.ok).toBe(true);
    expect(response.interactive).toBe(interactive);
    expect(response.version).toBe("2.1.325");
    expect(response.flag_auto_mode_present).toBe(false);
    expect(response.auto_mode).toEqual({ soft_deny: ["Soft: requires consent"], hard_deny: ["Hard: blocked"] });
  });
}

for (const placed of [true, false]) {
  test(`MCP報告は配置確認${placed}を応答し同じ要求を二重表示しない`, async ($, on) => {
    mock.env(on, { HOME: "/home/tester" });
    const clock = mock.clock(on);
    const id = "a".repeat(32);
    queue(on, "ui-session", id);
    let placements = 0;
    const responses: string[] = [];
    on("fs.read", () => ({ value: JSON.stringify({ id, operation: "send_to_user", input: { message: "表示する本文" }, expires: 99999999999 }) }));
    on("fs.write", (_$, e) => { responses.push(e.text); return { value: undefined }; });
    on("ui.place", () => {
      placements++;
      return { value: placed ? { isPlaced: true, requestId: "placed-row" } : { isPlaced: false, reason: "対応画面なし" } };
    });
    await $.turn.start({ text: "操作", turnId: "ui-turn" });
    await clock.advance(100);
    await clock.advance(100);
    expect(placements).toBe(1);
    const response = JSON.parse(responses.at(-1) ?? "{}");
    expect(response.id).toBe(id);
    expect(response.ok).toBe(placed);
    expect(response.notDelivered).toBe(placed ? undefined : true);
    if (placed) {
        const rendered = JSON.stringify(await $.ui.render({ surface: "terminal", component: "Placed", requestId: "placed-row", props: { plugin: "agent-toolkit", id } }));
      expect(rendered).toContain('"text":"表示する本文"');
      expect(rendered).not.toContain("送達時刻");
      assertOutputPolicy("send_first", response.reason);
    } else {
      expect(response.reason).toContain("対応画面なし");
      expect(response.reason).toContain("未送信");
      expect(response.reason).toContain("通常の応答本文で伝えて");
      expect(response.reason).not.toContain("送信済み");
    }
  });
}

for (const [label, input, placed, launched, writable, expected] of [
  ["完了報告を表示した", { message: "結論", kind: "completion" }, true, true, true, true],
  ["終了の要求を書けない", { message: "結論", kind: "completion" }, true, true, false, false],
  ["完了報告を表示できない", { message: "結論", kind: "completion" }, false, true, true, false],
  ["途中の報告を表示した", { message: "途中" }, true, true, true, false],
  ["モデル別の起動コマンドで始めていない", { message: "結論", kind: "completion" }, true, false, true, false],
] as const) {
  test(`終了の要求は完了報告の表示に成功した時だけ書き、書けなくても送達は成功と返す: ${label}`, async ($, on) => {
    const launch = "b".repeat(32);
    mock.env(on, { HOME: "/home/tester", ...(launched ? { AGENT_TOOLKIT_COMPLETION_LAUNCH_ID: launch } : {}) });
    const clock = mock.clock(on);
    const id = "a".repeat(32);
    queue(on, "ui-session", id);
    on("fs.read", () => ({ value: JSON.stringify({ id, operation: "send_to_user", input, expires: 99999999999 }) }));
    const writes = new Map<string, string>();
    on("fs.write", (_$, e) => {
      if (!writable && e.path.includes("completion-exit-") && e.text !== "{}") throw new Error("書き込めない");
      writes.set(e.path, e.text);
      return { value: undefined };
    });
    on("ui.place", () => ({ value: placed ? { isPlaced: true, requestId: "placed-row" } : { isPlaced: false, reason: "対応画面なし" } }));
    await $.turn.start({ text: "操作", turnId: "ui-turn" });
    writes.clear();
    await clock.advance(100);
    const directory = "/home/tester/.claude/agent-toolkit-function-hooks";
    const requested = writes.get(`${directory}/completion-exit-${launch}.txt`);
    expect(requested === undefined ? undefined : JSON.parse(requested)).toEqual(
      expected ? { status: "requested", session: "ui-session" } : undefined,
    );
    const response = [...writes].find(([path]) => path.includes("ui-response-"))?.[1] ?? "{}";
    expect(JSON.parse(response).ok).toBe(placed);
    if (placed) assertOutputPolicy("kind" in input ? "send_repeat" : "send_first", JSON.parse(response).reason);
  });
}

for (const invalid of [false, true]) {
  test(`配置結果が不明な報告を再配置せず、同じ回の次の報告には応答する: ${invalid ? "不正な結果" : "例外"}`, async ($, on) => {
    mock.env(on, { HOME: "/home/tester" });
    const clock = mock.clock(on);
    const session = "ui-session";
    const first = "1".repeat(32);
    const second = "2".repeat(32);
    on("session.id", () => ({ value: session }));
    on("turn.start", (_$, e) => ({ turnId: e.turnId }));
    on("fs.exists", () => ({ value: true }));
    on("fs.list", () => ({ value: [first, second].map((id) => ({
      name: `ui-request-${session}-${id}.txt`, kind: "file", size: 1, mtimeMs: 0, isLink: false,
    })) }));
    on("fs.read", (_$, e) => {
      const id = e.path.endsWith(`-${first}.txt`) ? first : second;
      return { value: JSON.stringify({ id, operation: "send_to_user", input: { message: "表示する本文" }, expires: 99999999999 }) };
    });
    const placements: string[] = [];
    on("ui.place", (_$, e) => {
      placements.push(e.id);
      if (e.id === first) {
        if (invalid) return { value: {} as never };
        throw new Error("配置結果を受け取れない");
      }
      return { value: { isPlaced: true, requestId: "placed-row" } };
    });
    const responses: { id: string; ok: boolean; reason: string; notDelivered?: true }[] = [];
    on("fs.write", (_$, e) => {
      if (e.path.includes(`ui-response-${session}-`)) responses.push(JSON.parse(e.text));
      return { value: undefined };
    });
    await $.turn.start({ text: "操作", turnId: "ui-turn" });
    await clock.advance(100);
    expect(responses.map(({ id, ok }) => ({ id, ok }))).toEqual([{ id: first, ok: false }, { id: second, ok: true }]);
    expect(responses[0]?.reason).toContain("配置結果を確認できません");
    expect(responses[0]?.reason).not.toContain("未送信");
    expect(responses[0]?.notDelivered).toBe(undefined);
    assertOutputPolicy("send_first", responses[1]?.reason ?? "");
    const rendered = JSON.stringify(await $.ui.render({ surface: "terminal", component: "Placed", requestId: "placed-row", props: { plugin: "agent-toolkit", id: second } }));
    expect(rendered).toContain('"text":"表示する本文"');
    await clock.advance(100);
    expect(placements).toEqual([first, second]);
    expect(responses).toHaveLength(2);
  });
}

test("未展開の本文参照は表示しない", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  const id = "f".repeat(32);
  queue(on, "ui-session", id);
  on("fs.read", () => ({ value: JSON.stringify({ id, operation: "send_to_user", input: { message: "別の本文", body_ref: "未展開の参照" }, expires: 99999999999 }) }));
  let placements = 0;
  on("ui.place", () => { placements++; return { value: { isPlaced: true, requestId: "placed-row" } }; });
  const replies: string[] = [];
  on("fs.write", (_$, e) => { replies.push(e.text); return { value: undefined }; });
  await $.turn.start({ text: "操作", turnId: "ui-turn" });
  await clock.advance(100);
  expect(placements).toBe(0);
  const response = JSON.parse(replies.at(-1) ?? "{}");
  expect(response.ok).toBe(false);
  expect(response.notDelivered).toBe(true);
  expect(response.reason).toContain("未送信");
});

test("MCP送信済みの詳しい案内は初回だけ返し、時刻の書式で警告しない", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  let id = "d".repeat(32);
  const responses: string[] = [];
  on("fs.list", () => ({ value: [{ name: `ui-request-guide-${id}.txt`, kind: "file", size: 1, mtimeMs: 0, isLink: false }] }));
  on("fs.exists", () => ({ value: true }));
  on("session.id", () => ({ value: "guide" }));
  on("turn.start", (_$, e) => ({ turnId: e.turnId }));
  on("fs.read", () => ({ value: JSON.stringify({ id, operation: "send_to_user", input: { message: id.startsWith("d") ? "初回の本文" : "終了時刻は15:2xです。" }, expires: 99999999999 }) }));
  on("fs.write", (_$, e) => { if (e.path.includes("/ui-response-")) responses.push(JSON.parse(e.text).reason); return { value: undefined }; });
  on("ui.place", () => ({ value: { isPlaced: true, requestId: "placed-row" } }));
  await $.turn.start({ text: "操作", turnId: "guide-turn" });
  await clock.advance(100);
  id = "e".repeat(32);
  await clock.advance(100);
  expect(responses.length).toBe(2);
  expect(responses[0]).toContain("最後は通常のテキストで回答");
  expect(responses[1]).not.toContain("通常のテキスト");
  assertOutputPolicy("send_repeat", responses[1]?.split("\n")[0] ?? "");
  expect(responses[1]).not.toContain("時刻の一部が伏せ字");
  expect(responses[0]).not.toContain("時刻の一部が伏せ字");
});

test("呼出しを識別できる報告でも時刻や項目の書式警告を返さない", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  const id = "f".repeat(32);
  queue(on, "warn-session", id);
  const responses: { reason: string }[] = [];
  on("fs.read", () => ({ value: JSON.stringify({ id, operation: "send_to_user", input: { message: "終了時刻は15:2xです。\n気付いた改善点:\n- 未処置", tool_use_id: "toolu_warn" }, expires: 99999999999 }) }));
  on("fs.write", (_$, e) => { if (e.path.includes("/ui-response-")) responses.push(JSON.parse(e.text)); return { value: undefined }; });
  on("ui.place", () => ({ value: { isPlaced: true, requestId: "placed-row" } }));
  await $.turn.start({ text: "操作", turnId: "warn-turn" });
  await clock.advance(100);
  expect(responses.length).toBe(1);
  assertOutputPolicy("send_first", responses[0]?.reason ?? "");
  expect(responses[0]?.reason).not.toContain("時刻の一部が伏せ字");
  expect(responses[0]?.reason).not.toContain("未処置");
});

test("報告の記録欄を送達資格にせず一度配置する", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  const id = "c".repeat(32);
  queue(on, "ui-session", id);
  let placements = 0;
  const responses: string[] = [];
  const message = "期待: 一覧が表示される。\n原因: 設定の読み違い。\n対策: 直した。\n確認: 再実行した。";
  on("fs.read", () => ({ value: JSON.stringify({ id, operation: "send_to_user", input: { message }, expires: 99999999999 }) }));
  on("fs.write", (_$, e) => { responses.push(e.text); return { value: undefined }; });
  on("ui.place", () => { placements++; return { value: { isPlaced: true, requestId: "placed-row" } }; });
  await $.turn.start({ text: "操作", turnId: "ui-turn" });
  await clock.advance(100);
  await clock.advance(100);
  expect(placements).toBe(1);
  const response = JSON.parse(responses.at(-1) ?? "{}");
  expect(response.ok).toBe(true);
  expect(response.reason).not.toContain("未送信");
  expect(response.resend).toBeUndefined();
  expect(response.reason).toContain("送信済み");
});

test("MCP圧縮要求を表示要求と分けて予約受付する", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  const id = "b".repeat(32);
  const responses: string[] = [];
  queue(on, "compact-ui-session", id);
  on("fs.read", () => ({ value: JSON.stringify({ id, operation: "compact_conversation", input: {}, expires: 99999999999 }) }));
  on("fs.write", (_$, e) => { responses.push(e.text); return { value: undefined }; });
  on("ui.place", () => { throw new Error("圧縮予約で画面へ配置しない"); });
  await $.turn.start({ text: "圧縮", turnId: "compact-ui-turn" });
  await clock.advance(100);
  const result = JSON.parse(responses.at(-1) ?? "{}");
  expect(result.id).toBe(id);
  expect(result.ok).toBe(true);
  expect(result.reason).toContain("完了ではない");
});

test("会話IDが切り替わった後も、新しい会話の要求へ応答し、期限切れの回収と終了の要求を新しい会話で行う", async ($, on) => {
  const launch = "b".repeat(32);
  mock.env(on, { HOME: "/home/tester", AGENT_TOOLKIT_COMPLETION_LAUNCH_ID: launch });
  const clock = mock.clock(on);
  let session = "before-clear";
  const ids: Record<string, string> = { "before-clear": "1".repeat(32), "after-clear": "2".repeat(32) };
  on("session.id", () => ({ value: session }));
  on("turn.start", (_$, e) => ({ turnId: e.turnId }));
  on("fs.exists", () => ({ value: true }));
  on("fs.list", () => ({ value: Object.entries(ids).flatMap(([owner, id]) => [
    { name: `ui-request-${owner}-${id}.txt`, kind: "file" as const, size: 1, mtimeMs: 0, isLink: false },
    { name: `ui-response-${owner}-${"e".repeat(32)}.txt`, kind: "file" as const, size: 1, mtimeMs: -200_000, isLink: false },
  ]) }));
  on("fs.read", (_$, e) => {
    const id = Object.values(ids).find((value) => e.path.endsWith(`-${value}.txt`));
    return { value: JSON.stringify({ id, operation: "send_to_user", input: { message: "結論", kind: "completion" }, expires: 99999999999 }) };
  });
  const writes = new Map<string, string>();
  on("fs.write", (_$, e) => { writes.set(e.path.slice(e.path.lastIndexOf("/") + 1), e.text); return { value: undefined }; });
  on("ui.place", () => ({ value: { isPlaced: true, requestId: "placed-row" } }));
  on("ui.toast", () => ({ value: undefined }));
  const cleaned: string[] = [];
  on("process.run", (_$, e) => {
    cleaned.push(e.argv.at(-1) ?? "");
    return { value: { exitCode: 1, stdout: "", stderr: "", isStdoutTruncated: false, isStderrTruncated: false } };
  });
  const answered = () => [...writes.keys()].filter((name) => name.startsWith("ui-response-"));
  await $.turn.start({ text: "操作", turnId: "before-turn" });
  await clock.advance(200);
  expect(answered()).toEqual([`ui-response-before-clear-${ids["before-clear"]}.txt`]);
  expect(cleaned).toEqual(["before-clear"]);
  session = "after-clear";
  await $.turn.start({ text: "続き", turnId: "after-turn" });
  await clock.advance(200);
  expect(answered().at(-1)).toBe(`ui-response-after-clear-${ids["after-clear"]}.txt`);
  expect(JSON.parse(writes.get(`completion-exit-${launch}.txt`) ?? "{}")).toEqual({ status: "requested", session: "after-clear" });
  expect(cleaned).toEqual(["before-clear", "after-clear"]);
});

type RuntimeStopEvidence = {
  receipt: { id: string; ok: boolean; reason: string };
  prompt: string;
  answer: string;
  output: object;
};

const runtimeStopEvidence = JSON.parse("null") as RuntimeStopEvidence | null;

test("反映予約はターン後に公開コマンドを一度実行し結果を通知する", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  const reservation = "c".repeat(32);
  const wait = "d".repeat(32);
  on("fs.list", () => ({ value: [reservation, wait].map((id) => ({ name: `ui-request-runtime-ui-session-${id}.txt`, kind: "file", size: 1, mtimeMs: 0, isLink: false })) }));
  let acknowledged = false;
  on("fs.exists", () => ({ value: true }));
  const commands: string[] = [];
  const prompts: string[] = [];
  let waits: string[] = [];
  const receipts = new Map<string, { ok: boolean; reason: string }>();
  on("session.id", () => ({ value: "runtime-ui-session" }));
  on("turn.start", (_$, e) => ({ turnId: e.turnId }));
  on("turn.complete", () => ({ text: "" }));
  on("state.set", { plugin: "agent-toolkit", key: "backgroundWaits" }, async (_$, e, next) => {
    const result = await next(e);
    waits = Object.keys(e.value ?? {});
    return result;
  });
  on("fs.read", (_$, e) => ({ value: JSON.stringify(e.path.includes("ui-response-")
    ? { id: reservation, collected: acknowledged }
    : e.path.endsWith(`-${wait}.txt`)
    ? { id: wait, operation: "background_task", input: { id: "owned-wait", command: "atk agents wait" }, expires: 99999999999 }
    : { id: reservation, operation: "apply_runtime_changes", input: { targets: ["plugins", "agents_server"], receiptProtocol: 1 }, expires: 99999999999 }) }));
  on("fs.write", (_$, e) => {
    if (e.path.includes("ui-response-")) {
      const receipt = JSON.parse(e.text);
      receipts.set(receipt.id, receipt);
    }
    return { value: undefined };
  });
  on("command.run", (_$, e) => { commands.push(`${e.command} ${e.args}`.trim()); return { text: "反映コマンドの応答", context: ["確認用の文脈"] }; });
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  await $.turn.start({ text: runtimeStopEvidence?.prompt ?? "反映", turnId: "runtime-ui-turn" });
  await clock.advance(100);
  expect(receipts.get(reservation)?.ok).toBe(true);
  expect(receipts.get(reservation)?.reason).toContain("まだ反映完了ではない");
  expect(commands).toEqual([]);
  if (runtimeStopEvidence) {
    const receipt = receipts.get(reservation);
    expect({ id: reservation, ok: receipt?.ok, reason: receipt?.reason }).toEqual(runtimeStopEvidence.receipt);
    expect(runtimeStopEvidence.output).toEqual({ terminalSequence: "\u0007" });
  }
  acknowledged = true;
  const completed = { answer: runtimeStopEvidence?.answer ?? "…", durationMs: 0, isAborted: false, turnId: "runtime-ui-turn", reason: "answer" as const };
  await $.turn.complete(completed);
  await clock.advance(0);
  await $.turn.complete(completed);
  await clock.advance(0);
  expect(commands).toEqual(["mcp reconnect plugin:agent-toolkit:agents_server", "reload-plugins --force"]);
  expect(prompts.length).toBe(1);
  expect(prompts[0]).toContain('source="runtime-changes"');
  expect(prompts[0]).toContain("確認用の文脈");
  expect(waits).toEqual(["owned-wait"]);
  await $.session.append({
    door: "delivery", origin: { kind: "composer" }, uuid: "5a19a2af-394f-4123-8c40-72e5e53e2d34",
    message: { type: "user", content: [{ type: "text", text: "<task-notification><task-id>owned-wait</task-id><status>completed</status></task-notification>" }] },
  });
  expect(waits).toEqual([]);
});

for (const expired of [false, true]) {
test(`Stop一覧から独立してREPL待機の期限を守る: ${expired}`, async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  let polling = true;
  on("clock.every", { ms: 100 }, async (_$, e) => {
    if (!polling) return { deny: "要求を取り込んだ後の反復は焦点試験の対象外" };
    await clock.sleep(e.ms);
    return { value: undefined };
  });
  const clock = mock.clock(on);
  let compactions = 0;
  const ids = ["d".repeat(32), "e".repeat(32)];
  on("fs.list", () => ({ value: ids.map((id) => ({ name: `ui-request-expiry-main-${id}.txt`, kind: "file", size: 1, mtimeMs: 0, isLink: false })) }));
  on("fs.exists", () => ({ value: true }));
  on("session.id", () => ({ value: "expiry-main" }));
  on("session.start", (_$, e) => ({ cwd: e.cwd }));
  let observed: string[] = [];
  on("state.set", { plugin: "agent-toolkit", key: "backgroundWaits" }, async (_$, e, next) => {
    const result = await next(e);
    observed = Object.keys(e.value ?? {});
    return result;
  });
  on("turn.start", (_$, e) => ({ turnId: e.turnId }));
  on("turn.complete", () => ({ text: "" }));
  on("session.usage", () => ({ value: { startedAt: 0, context: { tokens: 500_000, window: 1_000_000 }, rateLimits: [] } }));
  on("session.surfaces", () => ({ value: ["terminal"] }));
  on("ui.log", () => ({ value: undefined }));
  on("session.compact", () => { compactions++; return { messages: [{ role: "user", text: "保存した作業状態", toolUses: [] }] }; });
  on("process.run", () => ({ value: { exitCode: 0, stdout: '{"eligible":true}', stderr: "", isStdoutTruncated: false, isStderrTruncated: false } }));
  on("fs.read", (_$, e) => {
    if (!e.path.includes("ui-request-")) return { value: "consumed" };
    const id = ids.find((id) => e.path.includes(id)) ?? "";
    return { value: JSON.stringify({ id, operation: id === ids[1] ? "background_snapshot" : "repl_bash_started",
      input: id === ids[1] ? { ids: [] } : { id: "same-repl-id", command: "atk agents wait", expires: (Date.now() + (expired ? 5000 : 90_000)) / 1000 },
      created: id === ids[1] ? "2" : "1", expires: 99999999999 }) };
  });
  on("fs.write", () => ({ value: undefined }));
  await $.session.start({ cwd: "/work", surface: null, isInteractive: true });
  await $.turn.start({ text: "復帰", turnId: "expiry-turn" });
  await clock.advance(200);
  await $.turn.complete({ answer: "", durationMs: 0, isAborted: false, turnId: "expiry-turn", reason: "answer" });
  polling = false;
  expect(observed).toEqual(["same-repl-id"]);
  await clock.advance(60_000);
  expect(observed).toEqual(expired ? [] : ["same-repl-id"]);
  expect(compactions).toBe(0);
});
}

const SEND_TO_USER = "mcp__plugin_agent-toolkit_agents_server__send_to_user";

function call(message: string) {
  return { tool_use_id: `use-${message}`, tool: SEND_TO_USER, input: { message }, isRunning: false, isErrored: false, isInterrupted: false, output: "ok" };
}

for (const status of ["isErrored", "isRunning", "isInterrupted"] as const) {
test(`${status}の送信本文を既定の描画へ渡さず、診断と許可後の本文は保つ`, async ($, on) => {
  const body = "送り直す本文";
  const denied = { ...call(body), [status]: true, output: "Permission denied" };
  const retry = { ...call(body), tool_use_id: "retry" };
  const inputs: unknown[] = [];
  on("ui.render", { component: "ToolUse" }, (_$, e, next) => {
    inputs.push([e.props.input, e.props.output]);
    return next(e);
  });
  on("ui.render", { component: "ToolGroup" }, (_$, e, next) => {
    inputs.push(e.props.calls.map(({ input }) => input));
    return next(e);
  });
  await $.ui.render({ surface: "terminal", component: "ToolUse", requestId: "denied", props: denied });
  await $.ui.render({ surface: "terminal", component: "ToolGroup", requestId: "mixed", props: { calls: [denied, retry], isActive: false, isExpanded: false } });
  expect(inputs).toEqual([[{}, "Permission denied"], [{}, { message: body }]]);
  const allowed = await $.ui.render({ surface: "terminal", component: "ToolUse", requestId: "retry", props: retry });
  expect(JSON.stringify(allowed)).toContain('"Markdown","props":{"text":"送り直す本文"}');
});
}

test("会話の再開後は置いた行が無い送達本文をツール入力から描き、稼働中に置いた本文は二重に描かない", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  const id = "b".repeat(32);
  queue(on, "resume-session", id);
  on("fs.read", () => ({ value: JSON.stringify({ id, operation: "send_to_user", input: { message: "稼働中に置いた本文", tool_use_id: "use-live" }, expires: 99999999999 }) }));
  on("fs.write", () => ({ value: undefined }));
  on("ui.place", () => ({ value: { isPlaced: true, requestId: "placed-row" } }));
  const resumed = await $.ui.render({ surface: "terminal", component: "ToolUse", requestId: "use-resumed", props: call("再開後に読む本文") });
  expect(JSON.stringify(resumed)).toContain('"Markdown","props":{"text":"再開後に読む本文"}');
  await $.turn.start({ text: "操作", turnId: "resume-turn" });
  await clock.advance(100);
  const live = await $.ui.render({ surface: "terminal", component: "ToolUse", requestId: "use-live", props: { ...call("稼働中に置いた本文"), tool_use_id: "use-live" } });
  expect(JSON.stringify(live)).not.toContain('"Markdown"');
  const earlier = await $.ui.render({ surface: "terminal", component: "ToolUse", requestId: "use-earlier", props: { ...call("稼働中に置いた本文"), tool_use_id: "use-earlier" } });
  expect(JSON.stringify(earlier)).toContain('"Markdown","props":{"text":"稼働中に置いた本文"}');
});

const completionBody = "最終報告。\n\n以上で、このセッションの作業は全て終わった。";
const completionId = "a".repeat(32);

for (const input of [{ message: "送達時の原文でない本文" }, { body_ref: "編集された参照元" }]) {
  test(`再開後に成功IDの当会話のコピーだけを描く: ${Object.keys(input)[0]}`, async ($, on) => {
    mock.env(on, { CLAUDE_CONFIG_DIR: "/isolated/config" });
    on("session.id", () => ({ value: "resumed-owner" }));
    const reads: string[] = [];
    on("fs.read", (_$, e) => {
      reads.push(e.path);
      return { value: JSON.stringify(completionBody) };
    });
    const output = [{ type: "text", text: JSON.stringify({ ok: true, id: completionId }) }];
    const rendered = await $.ui.render({ surface: "terminal", component: "ToolUse", requestId: "after-resume", props: {
      ...call("unused"), input: { kind: "completion", ...input }, output,
    } });
    expect(JSON.stringify(rendered)).toContain(JSON.stringify(completionBody));
    expect(reads).toEqual([`/isolated/config/agent-toolkit-function-hooks/completion-receipts/resumed-owner/${completionId}.json`]);
  });
}

test("成功の同一送達だけを配置済みとして扱い、本文が同じ別IDを消さない", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  const id = completionId;
  const other = "b".repeat(32);
  queue(on, "live-owner", id);
  on("fs.read", (_$, e) => ({ value: e.path.endsWith(`/${other}.json`) ? JSON.stringify(completionBody) :
    JSON.stringify({ id, operation: "send_to_user", input: { kind: "completion", message: completionBody }, expires: 99999999999 }),
  }));
  const writes: { id: string; ok: boolean }[] = [];
  on("fs.write", (_$, e) => {
    if (e.path.includes("/ui-response-")) writes.push(JSON.parse(e.text));
    return { value: undefined };
  });
  on("ui.place", () => ({ value: { isPlaced: true, requestId: "completion-row" } }));
  const expansions: boolean[] = [];
  on("ui.render", { component: "ToolGroup" }, (_$, e, next) => {
    expansions.push(e.props.isExpanded);
    return next(e);
  });
  await $.turn.start({ text: "操作", turnId: "live-turn" });
  await clock.advance(100);
  const receipt = writes.find((item) => item.id === id && item.ok);
  expect(receipt).toBeDefined();
  const placed = await $.ui.render({ surface: "terminal", component: "Placed", requestId: "completion-row",
    props: { plugin: "agent-toolkit", id },
  });
  expect(JSON.stringify(placed)).toContain(JSON.stringify(completionBody));
  const raw = { ...call("unused"), input: { kind: "completion", message: "最終報告。" } };
  const same = await $.ui.render({ surface: "terminal", component: "ToolUse", requestId: "live", props: {
    ...raw, tool_use_id: "live-use", output: JSON.stringify(receipt),
  } });
  expect(JSON.stringify(same)).not.toContain('"Markdown"');
  const distinct = await $.ui.render({ surface: "terminal", component: "ToolUse", requestId: "past", props: {
    ...raw, tool_use_id: "past-use", input: { kind: "completion", message: completionBody }, output: { ok: true, id: other },
  } });
  expect(JSON.stringify(distinct)).toContain(JSON.stringify(completionBody));
  const ordinary = await $.ui.render({ surface: "terminal", component: "ToolUse", requestId: "ordinary", props: {
    ...call(completionBody), tool_use_id: "ordinary-use", output: { ok: true, id: other },
  } });
  expect(JSON.stringify(ordinary)).toContain(JSON.stringify(completionBody));

  for (const received of [id, other]) {
    await $.ui.render({ surface: "terminal", component: "ToolGroup", requestId: received, props: {
      calls: [{ ...raw, input: { kind: "completion", body_ref: "保存空間の本文" }, output: { ok: true, id: received } }],
      isActive: false, isExpanded: false,
    } });
  }
  expect(expansions).toEqual([false, true]);
});

test("別会話・不正なID・失敗・未確定では完了コピーを使わず、旧messageは保つ", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  on("session.id", () => ({ value: "another-session" }));
  const reads: string[] = [];
  on("fs.read", (_$, e) => {
    reads.push(e.path);
    return { value: e.path.includes("/owning-session/") ? JSON.stringify(completionBody) : "not a snapshot" };
  });
  const raw = { ...call("unused"), input: { kind: "completion", body_ref: "/owning-session/shared-source.md" } };
  for (const [i, props] of [
    { ...raw, output: { ok: true, id: completionId } },
    { ...raw, output: { ok: false, id: completionId } },
    { ...raw, output: { ok: true, id: "../owning-session/" + completionId } },
    { ...raw, isRunning: true, output: { ok: true, id: completionId } },
    { ...raw, input: { ...raw.input, message: "両方を指定" }, output: { ok: true, id: completionId } },
  ].entries()) {
    const rendered = await $.ui.render({ surface: "terminal", component: "ToolUse", requestId: `rejected-${i}`, props });
    expect(JSON.stringify(rendered)).not.toContain('"Markdown"');
  }
  expect(reads).toEqual([`/home/tester/.claude/agent-toolkit-function-hooks/completion-receipts/another-session/${completionId}.json`]);
  const legacy = await $.ui.render({ surface: "terminal", component: "ToolUse", requestId: "legacy", props: {
    ...call(completionBody), input: { kind: "completion", message: completionBody }, output: "ok",
  } });
  expect(JSON.stringify(legacy)).toContain(JSON.stringify(completionBody));
});

test("再開後にまとめられた送達は展開して呼び出しごとに描く", async ($, on) => {
  const expanded: boolean[] = [];
  on("ui.render", { component: "ToolGroup" }, (_$, e, next) => {
    expanded.push(e.props.isExpanded);
    return next(e);
  });
  await $.ui.render({ surface: "terminal", component: "ToolGroup", requestId: "group", props: { calls: [call("一つ目"), call("二つ目")], isActive: false, isExpanded: false } });
  expect(expanded).toEqual([true]);
});

for (const [label, stored, text] of [
  ["新形式", "本文", "本文"],
  ["旧形式", { message: "旧バージョンの本文", placedAt: 10 }, "旧バージョンの本文"],
] as const) {
  test(`配置済みの行は${label}の保存状態から本文だけを描き、送達時刻を描かない`, async ($, on) => {
    const id = "d".repeat(32);
    on("state.get", () => ({ value: { value: { [id]: stored }, version: 1 } }));
    expect(placedMessage(stored)).toBe(text);
    const rendered = JSON.stringify(await $.ui.render({ surface: "terminal", component: "Placed", requestId: "stored-row", props: { plugin: "agent-toolkit", id } }));
    expect(rendered).toContain(`"text":"${text}"`);
    expect(rendered).not.toContain("送達時刻");
  });
}
