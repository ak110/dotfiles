import { expect, mock, test } from "claude-code/testing";

for (const scenario of ["ターンを続ける会話", "受付期限より長いターン", "未回収", "ユーザーによる中断", "旧MCP"] as const) {
test(`反映予約とターン境界: ${scenario}`, async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  let polling = true;
  on("clock.every", { ms: 100 }, async (_$, e) => {
    if (!polling) return { deny: "この試験の要求は取り込み済み" };
    await clock.sleep(e.ms);
    return { value: undefined };
  });
  const clock = mock.clock(on);
  let acknowledged = false;
  const aborted: string[] = [];
  const commands: string[] = [];
  const prompts: string[] = [];
  let receipt: { ok: boolean; reason: string } | undefined;
  const id = "c".repeat(32);
  const request = `ui-request-runtime-change-test-${id}.txt`;
  on("session.id", () => ({ value: "runtime-change-test" }));
  on("fs.exists", () => ({ value: true }));
  on("fs.list", () => ({ value: [{ name: request, kind: "file", size: 1, mtimeMs: 0, isLink: false }] }));
  on("fs.read", (_$, e) => ({ value: JSON.stringify(e.path.includes("ui-response-")
    ? { id, collected: acknowledged }
    : { id, operation: "apply_runtime_changes", input: { targets: ["agents_server"], receiptProtocol: scenario === "旧MCP" ? undefined : 1 }, expires: 99999999999 }) }));
  on("fs.write", (_$, e) => {
    if (e.path.includes("ui-response-")) receipt = JSON.parse(e.text);
    return { value: undefined };
  });
  on("turn.abort", (_$, e) => { aborted.push(e.turnId); return { value: undefined }; });
  on("turn.step", { turnId: /./ }, async function* (_$, e) {
    return { turnId: e.turnId, index: e.index, answer: "", toolUses: [], stopReason: null, usage: null };
  });
  on("turn.complete", () => ({ text: "" }));
  on("command.run", (_$, e) => { commands.push(e.command); return { text: "再接続の応答" }; });
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  on("turn.start", (_$, e) => ({ turnId: e.turnId }));
  await $.turn.start({ turnId: "main", text: "反映" });
  await clock.advance(100);
  expect(receipt?.ok).toBe(scenario !== "旧MCP");
  if (scenario === "旧MCP") expect(receipt?.reason).toContain("mcp__agent-toolkit__reconnect_mcp");
  const step = { turnId: "main", index: 1, model: "haiku", messageCount: 2 };
  for await (const _chunk of $.turn.step(step)) {}
  acknowledged = scenario !== "未回収";
  for await (const _chunk of $.turn.step({ ...step, turnId: "sub", agentId: "child" })) {}
  expect(aborted).toEqual([]);
  if (scenario === "ユーザーによる中断" || scenario === "旧MCP") {
    await $.turn.complete({ turnId: "main", isAborted: true, reason: "aborted", answer: "", durationMs: 0 });
    await $.turn.start({ turnId: "following", text: "別の依頼" });
    for await (const _chunk of $.turn.step({ ...step, turnId: "following" })) {}
    await clock.advance(0);
    expect(aborted).toEqual([]);
    expect(commands).toEqual([]);
    expect(prompts).toEqual([]);
    return;
  }
  if (scenario === "受付期限より長いターン") {
    polling = false;
    await clock.advance(200);
    acknowledged = false;
    await clock.advance(121_000);
  }
  for await (const _chunk of $.turn.step(step)) {}
  if (scenario === "未回収") {
    expect(aborted).toEqual([]);
    await $.turn.complete({ turnId: "main", isAborted: false, reason: "answer", answer: "", durationMs: 0 });
    await clock.advance(0);
    expect(commands).toEqual([]);
    expect(prompts).toEqual([]);
    return;
  }
  expect(aborted).toEqual(["main"]);
  expect(commands).toEqual([]);
  await $.turn.complete({ turnId: "main", isAborted: true, reason: "aborted", answer: "", durationMs: 0 });
  await clock.advance(0);
  expect(commands).toEqual(["mcp"]);
  expect(prompts.length).toBe(1);
  expect(prompts[0]).toContain("再接続の応答");
});
}

test("reconnect_mcpの予約は、ターンを続ける会話でも次の境界で区切って再接続する", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  const aborted: string[] = [];
  const commands: string[] = [];
  const prompts: string[] = [];
  on("session.id", () => ({ value: "reconnect-test" }));
  on("fs.list", () => ({ value: [] }));
  on("fs.exists", () => ({ value: false }));
  on("fs.write", () => ({ value: undefined }));
  on("turn.abort", (_$, e) => { aborted.push(e.turnId); return { value: undefined }; });
  on("turn.step", { turnId: /./ }, async function* (_$, e) {
    return { turnId: e.turnId, index: e.index, answer: "", toolUses: [], stopReason: null, usage: null };
  });
  on("turn.complete", () => ({ text: "" }));
  on("command.run", (_$, e) => { commands.push(`${e.command} ${e.args}`); return { text: "再接続の応答" }; });
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  on("turn.start", (_$, e) => ({ turnId: e.turnId }));
  await $.turn.start({ turnId: "loop", text: "巡回" });
  const reserved = await $.tool.call({ tool: "mcp__agent-toolkit__reconnect_mcp", server: "agents_server", tool_use_id: "toolu_reconnect" });
  expect(JSON.stringify(reserved)).toContain("applyBy");
  const step = { turnId: "loop", index: 1, model: "haiku", messageCount: 2 };
  for await (const _chunk of $.turn.step(step)) {}
  expect(aborted).toEqual(["loop"]);
  await $.turn.complete({ turnId: "loop", isAborted: true, reason: "aborted", answer: "", durationMs: 0 });
  await clock.advance(0);
  expect(commands).toEqual(["mcp reconnect plugin:agent-toolkit:agents_server"]);
  expect(prompts.length).toBe(1);
  expect(prompts[0]).toContain("再接続の応答");
});
