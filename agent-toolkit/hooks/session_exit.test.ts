import type { On } from "claude-code";
import { expect, mock, test } from "claude-code/testing";
import { PERIODIC_RECHECK_MARKER } from "./periodic_recheck.ts";

// 終了要求を受けた`turn.complete`が、セッション限りのcron taskを削除してから`/exit`を実行することを検証する。
// cron taskが残ったまま`/exit`を実行すると、無人の常駐セッションが確認画面で止まる。

type Job = { id: string; durable?: boolean; prompt?: string };

type Options = {
  completion?: string;
  completionSurfaces?: ("terminal" | "desktop")[];
  request?: string;
  rotationVerdict?: string;
  jobs?: Job[];
  decisions?: Record<string, "allow" | "ask" | "deny">;
  env?: Record<string, string>;
  listThrows?: boolean;
  listResponse?: "error" | "deny";
  beforeList?: () => Promise<void>;
  recheck?: string;
  deleteResponse?: "error" | "deny";
  tools?: string[];
  exitThrows?: boolean;
};

const REQUEST_PATH = "/home/tester/.claude/agent-toolkit-function-hooks/request-sess-1.txt";
const ROTATION_VERDICT_PATH = "/home/tester/.claude/agent-toolkit-function-hooks/rotation-verdict-sess-1.txt";
const RECHECK_PATH = "/home/tester/.claude/agent-toolkit-function-hooks/recheck-sess-1.txt";
const LAUNCH = "a".repeat(32);
const COMPLETION_PATH = `/home/tester/.claude/agent-toolkit-function-hooks/completion-exit-${LAUNCH}.txt`;
const COMMON_PROMPT = `${PERIODIC_RECHECK_MARKER}\n共通の定期再確認\n</atk-auto>`;

function engine(on: On, options: Options): { calls: string[]; writes: Map<string, string>; checks: string[]; argv: (readonly string[])[] } {
  const calls: string[] = [];
  const checks: string[] = [];
  const writes = new Map<string, string>();
  const argv: (readonly string[])[] = [];
  on("session.id", () => ({ value: "sess-1" }));
  if (options.completion !== undefined) {
    on("session.surfaces", () => ({ value: options.completionSurfaces ?? ["terminal"] }));
  }
  on("env.get", (_$, e) => ({
    value: e.name === "HOME" ? "/home/tester" :
      e.name === "AGENT_TOOLKIT_COMPLETION_LAUNCH_ID" && options.completion !== undefined ? LAUNCH : options.env?.[e.name],
  }));
  on("fs.exists", (_$, e) => ({ value: e.path === COMPLETION_PATH && options.completion !== undefined }));

  on("fs.read", (_$, e) => {
    if (e.path === COMPLETION_PATH && options.completion !== undefined) {
      return { value: writes.get(e.path) ?? JSON.stringify({ session: "sess-1", call: "tool-1", status: options.completion }) };
    }

    if (e.path === ROTATION_VERDICT_PATH && (writes.has(e.path) || options.rotationVerdict !== undefined)) {
      return { value: writes.get(e.path) ?? options.rotationVerdict! };
    }
    if (e.path === RECHECK_PATH && options.recheck !== undefined) return { value: writes.get(e.path) ?? options.recheck };
    if (e.path !== REQUEST_PATH) {
      throw Object.assign(new Error(`ENOENT: ${e.path}`), { code: "ENOENT" });
    }
    return { value: writes.get(e.path) ?? options.request ?? "consumed" };
  });
  on("fs.write", (_$, e) => {
    writes.set(e.path, e.text);
    return { value: undefined };
  });
  const tools = options.tools ?? ["CronList", "CronDelete"];
  on("tool.list", () => ({ value: tools.map((name) => ({ name, description: name, mcp: false })) }));
  on("tool.check", (_$, e) => {
    checks.push(e.tool);
    if (!tools.includes(e.tool)) throw new Error(`$.tool.check: no tool named "${e.tool}" in this session`);
    return { decision: options.decisions?.[e.tool] ?? "allow" };
  });
  on("tool.call", { tool: "CronList" }, async () => {
    calls.push("CronList");
    if (options.beforeList) await options.beforeList();
    if (options.listThrows) throw new Error("CronList failed");
    if (options.listResponse === "error") return { isError: true as const, result: "CronList failed", text: "CronList failed" };
    if (options.listResponse === "deny") return { deny: "CronList denied" };
    return { result: { jobs: (options.jobs ?? []).map((job) => ({ cron: "*/30 * * * *", humanSchedule: "Every 30 minutes", prompt: "p", ...job })) } };
  });
  on("tool.call", { tool: "CronCreate" }, () => {
    calls.push("CronCreate");
    return { result: { id: "mounted" } };
  });
  on("tool.call", { tool: "CronDelete" }, (_$, e) => {
    calls.push(`CronDelete:${e.id}`);
    if (options.deleteResponse === "deny") return { deny: "削除が拒否された" };
    if (options.deleteResponse === "error") return { isError: true as const, result: "削除エラー", text: "削除エラー" };
    return { result: { id: e.id } };
  });
  on("process.run", (_$, e) => {
    argv.push(e.argv);
    const result = e.argv.includes("--prompt-only") ? COMMON_PROMPT : { cron: "*/30 * * * *", prompt: COMMON_PROMPT };
    return { value: { exitCode: 0, stdout: JSON.stringify(result), stderr: "", isStdoutTruncated: false, isStderrTruncated: false } };
  });
  on("command.run", (_$, e) => {
    calls.push(`command:${e.command}`);
    if (options.exitThrows) throw new Error("exit failed");
    return {};
  });
  on("turn.complete", (_$, e) => ({ text: e.answer }));
  return { calls, writes, checks, argv };
}

const MAIN_TURN = { answer: "", durationMs: 0, isAborted: false, turnId: "t1", reason: "answer" as const };

test("終了要求があれば非durableのcron taskだけを削除してから/exitを実行する", async ($, on) => {
  const { calls, writes } = engine(on, {
    request: "requested",
    jobs: [{ id: "a1", durable: false }, { id: "b2", durable: true }, { id: "c3" }],
  });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "CronDelete:a1", "CronDelete:c3", "command:exit"]);
  expect(writes.get(REQUEST_PATH)).toBe("consumed");
});

test("許可がallowでなければ削除せずに/exitを実行する", async ($, on) => {
  const { calls } = engine(on, {
    request: "requested",
    jobs: [{ id: "a1" }],
    decisions: { CronDelete: "ask" },
  });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "command:exit"]);
});

test("一覧の取得が許可されなければ一覧を呼ばずに/exitを実行する", async ($, on) => {
  const { calls } = engine(on, { request: "requested", jobs: [{ id: "a1" }], decisions: { CronList: "deny" } });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["command:exit"]);
});

test("一覧の取得が例外になっても/exitを実行する", async ($, on) => {
  const { calls } = engine(on, { request: "requested", listThrows: true });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "command:exit"]);
});

test("一覧がエラー応答なら削除せずに/exitを実行する", async ($, on) => {
  const { calls } = engine(on, { request: "requested", jobs: [{ id: "a1" }], listResponse: "error" });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "command:exit"]);
});

test("一覧が拒否応答なら削除せずに/exitを実行する", async ($, on) => {
  const { calls } = engine(on, { request: "requested", jobs: [{ id: "a1" }], listResponse: "deny" });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "command:exit"]);
});

test("終了要求がrequestedでなければ一覧も/exitも呼ばない", async ($, on) => {
  const { calls } = engine(on, { request: "consumed", jobs: [{ id: "a1" }] });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual([]);
});

test("全待機終了の判定は共通promptのtaskだけを一度回収する", async ($, on) => {
  const { calls, writes, argv } = engine(on, {
    recheck: "complete",
    jobs: [{ id: "common", prompt: COMMON_PROMPT }, { id: "other" }, { id: "durable", prompt: COMMON_PROMPT, durable: true }, { id: "obligation", prompt: COMMON_PROMPT.replace("</atk-auto>", "期限監視\n</atk-auto>") }],
  });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "CronDelete:common"]);
  expect(writes.get(RECHECK_PATH)).toBe("consumed");
  const invocation = argv[0] ?? [];
  const [launcher, target, command, option] = invocation.slice(-4);
  expect(invocation.slice(0, -4)).toEqual(["uv", "run", "--no-cache", "--no-config", "--no-project", "--python", "3.15", "python"]);
  expect(launcher?.endsWith("/scripts/launch.py")).toBe(true);
  expect(target).toBe(launcher?.replace(/\/scripts\/launch\.py$/, "/agent_toolkit/atk.py"));
  expect([command, option]).toEqual(["wait-schedule", "--prompt-only"]);
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "CronDelete:common"]);
});

for (const recheck of [undefined, "pending", "unknown", "consumed", "broken"]) {
  test(`待機判定${recheck}ではtaskを保持する`, async ($, on) => {
    const { calls } = engine(on, { recheck, jobs: [{ id: "common", prompt: COMMON_PROMPT }] });
    await $.turn.complete(MAIN_TURN);
    expect(calls).toEqual([]);
  });
}

test("背景だけの待機では定期確認を1回作る", async ($, on) => {
  const { calls } = engine(on, { recheck: "pending-background", tools: ["CronList", "CronDelete", "CronCreate"] });
  await $.turn.complete(MAIN_TURN);
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "CronCreate"]);
});

for (const [name, value] of [
  ["AGENT_TOOLKIT_DELEGATED_SESSION", "1"],
  ["AGENT_TOOLKIT_OWNER_SESSION", "owner"],
  ["AGENT_TOOLKIT_DELEGATED_SESSION", "0"],
] as const) {
  test(`背景だけの待機でCronCreateがaskのとき、メインだけに警告する: ${name}=${value}`, async ($, on) => {
    const clock = mock.clock(on);
    const prompts: string[] = [];
    on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
    const { calls, checks, writes, argv } = engine(on, {
      recheck: "pending-background",
      tools: ["CronList", "CronDelete", "CronCreate"],
      decisions: { CronCreate: "ask" },
      env: { [name]: value },
    });
    await $.turn.complete(MAIN_TURN);
    await clock.advance(1);
    expect(writes.get(RECHECK_PATH)).toBe("consumed");
    if (value === "0") {
      expect(checks).toContain("CronCreate");
      expect(calls).toEqual(["CronList"]);
      expect(prompts.length).toBe(1);
      expect(prompts[0]).toContain("`CronCreate`の許可の判定が`ask`");
      expect(prompts[0]).toContain(".claude/settings.local.json");
    } else {
      expect(checks).toEqual([]);
      expect(calls).toEqual([]);
      expect(argv).toEqual([]);
      expect(prompts).toEqual([]);
    }
  });
}

test("既存の定期確認があれば背景待ちで増やさない", async ($, on) => {
  const { calls } = engine(on, { recheck: "pending-background", jobs: [{ id: "common", prompt: COMMON_PROMPT }] });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList"]);
});

for (const deleteResponse of ["error", "deny"] as const) {
  test(`通常回収の削除${deleteResponse}は同じ会話へ理由を返す`, async ($, on) => {
    const clock = mock.clock(on);
    const prompts: string[] = [];
    on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
    const { calls } = engine(on, { recheck: "complete", deleteResponse, jobs: [{ id: "common", prompt: COMMON_PROMPT }] });
    await $.turn.complete(MAIN_TURN);
    await clock.advance(1);
    expect(calls).toEqual(["CronList", "CronDelete:common"]);
    expect(prompts[0]).toContain("common");
    expect(prompts[0]).toContain("次にターンを終えるとき");
  });
}

test("追加義務付きtaskは通常回収で保持し終了要求で回収する", async ($, on) => {
  const options: Options = { recheck: "complete", jobs: [{ id: "obligation", prompt: COMMON_PROMPT.replace("</atk-auto>", "測定コマンド: date +%s、閾値: 3600秒\n</atk-auto>") }] };
  const { calls } = engine(on, options);
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList"]);
  options.request = "requested";
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "CronList", "CronDelete:obligation", "command:exit"]);
});

test("削除拒否後も次の有効なStop判定で再評価できる", async ($, on) => {
  const clock = mock.clock(on);
  const prompts: string[] = [];
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  const options: Options = { recheck: "complete", deleteResponse: "deny", jobs: [{ id: "common", prompt: COMMON_PROMPT }] };
  const { calls, writes } = engine(on, options);
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1);
  options.deleteResponse = undefined;
  writes.set(RECHECK_PATH, "complete");
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "CronDelete:common", "CronList", "CronDelete:common"]);
  expect(prompts.length).toBe(1);
});

test("回収の同一失敗を省き、未点検・対象変更・解消後の再発を区別する", async ($, on) => {
  const clock = mock.clock(on);
  const prompts: string[] = [];
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  const options: Options = { recheck: "complete", deleteResponse: "deny", jobs: [{ id: "common", prompt: COMMON_PROMPT }] };
  const { writes } = engine(on, options);
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1);
  await $.turn.complete(MAIN_TURN);
  writes.set(RECHECK_PATH, "complete");
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1);
  expect(prompts.length).toBe(1);
  options.jobs = [{ id: "other", prompt: COMMON_PROMPT }];
  writes.set(RECHECK_PATH, "complete");
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1);
  options.jobs = [{ id: "common", prompt: COMMON_PROMPT }];
  writes.set(RECHECK_PATH, "complete");
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1);
  expect(prompts.length).toBe(3);
  options.deleteResponse = undefined;
  writes.set(RECHECK_PATH, "complete");
  await $.turn.complete(MAIN_TURN);
  options.deleteResponse = "deny";
  writes.set(RECHECK_PATH, "complete");
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1);
  expect(prompts.length).toBe(4);
});

test("定期確認の回収失敗を渡せなかった時は次の失敗で再案内する", async ($, on) => {
  const clock = mock.clock(on);
  let attempts = 0;
  const delivered: string[] = [];
  on("prompt.submit", (_$, e) => {
    attempts++;
    if (attempts === 1) throw new Error("試験: 通知の受け渡し失敗");
    delivered.push(e.text);
    return { text: "" };
  });
  const options: Options = { recheck: "complete", deleteResponse: "deny", jobs: [{ id: "common", prompt: COMMON_PROMPT }] };
  const { calls, writes } = engine(on, options);
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1).catch(() => undefined);
  expect(attempts).toBe(1);
  expect(delivered).toEqual([]);
  for (let repeat = 0; repeat < 2; repeat++) {
    writes.set(RECHECK_PATH, "complete");
    await $.turn.complete(MAIN_TURN);
    await clock.advance(1);
  }
  expect(calls).toEqual(Array.from({ length: 3 }, () => ["CronList", "CronDelete:common"]).flat());
  expect(attempts).toBe(2);
  expect(delivered.length).toBe(1);
  expect(delivered[0]).toContain("common");
});

test("定期確認の回収案内は予約中に同じ失敗を重ねず、対象が変われば差し替える", async ($, on) => {
  const clock = mock.clock(on);
  const delivered: string[] = [];
  on("prompt.submit", (_$, e) => { delivered.push(e.text); return { text: "" }; });
  const options: Options = { recheck: "complete", deleteResponse: "deny", jobs: [{ id: "common", prompt: COMMON_PROMPT }] };
  const { writes } = engine(on, options);
  await $.turn.complete(MAIN_TURN);
  writes.set(RECHECK_PATH, "complete");
  await $.turn.complete(MAIN_TURN);
  options.jobs = [{ id: "other", prompt: COMMON_PROMPT }];
  writes.set(RECHECK_PATH, "complete");
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1);
  expect(delivered.length).toBe(1);
  expect(delivered[0]).toContain("other");
});

test("通常回収の削除許可がaskなら呼び出さず理由を届ける", async ($, on) => {
  const clock = mock.clock(on);
  const prompts: string[] = [];
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  const { calls } = engine(on, { recheck: "complete", decisions: { CronDelete: "ask" }, jobs: [{ id: "common", prompt: COMMON_PROMPT }] });
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1);
  expect(calls).toEqual(["CronList"]);
  expect(prompts[0]).toContain("common: ask");
});

test("CronList非公開の探索は回収を適用せず、正常な最終返却を通知応答で上書きしない", async ($, on) => {
  const clock = mock.clock(on);
  const answer = "調査結果を返す。";
  let latest = answer;
  const prompts: string[] = [];
  on("prompt.submit", (_$, e) => { prompts.push(e.text); latest = "警告への応答"; return { text: latest }; });
  const { calls, checks } = engine(on, { recheck: "complete", tools: ["Read", "Glob", "Grep", "Bash"] });
  const result = await $.turn.complete({ ...MAIN_TURN, answer });
  await clock.advance(1);
  expect(result.text).toBe(answer);
  expect(latest).toBe(answer);
  expect(checks).toEqual([]);
  expect(calls).toEqual([]);
  expect(prompts).toEqual([]);
});

test("所有taskを確認した後のCronDelete非公開は対象IDを含む本当の回収失敗として通知する", async ($, on) => {
  const clock = mock.clock(on);
  const prompts: string[] = [];
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  const { calls } = engine(on, { recheck: "complete", tools: ["CronList"], jobs: [{ id: "common", prompt: COMMON_PROMPT }] });
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1);
  expect(calls).toEqual(["CronList"]);
  expect(prompts[0]).toContain("common");
  expect(prompts[0]).toContain("次にターンを終えるとき");
});

test("CronListが公開されても所有taskが無い通常終了は通知を作成せず結果を保持する", async ($, on) => {
  const clock = mock.clock(on);
  const prompts: string[] = [];
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "警告への応答" }; });
  const { calls } = engine(on, { recheck: "complete", jobs: [] });
  const result = await $.turn.complete({ ...MAIN_TURN, answer: "正常な調査結果" });
  await clock.advance(1);
  expect(calls).toEqual(["CronList"]);
  expect(prompts).toEqual([]);
  expect(result.text).toBe("正常な調査結果");
});

// Stopが全待機の終了を判定した時点の回収要求（`periodic_recheck_collect`）を、modの要求処理へ読ませる。
function collectRequest(on: On, options: { deleteDecision?: "allow" | "deny"; promptOutput?: string } = {}) {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  const id = "c".repeat(32);
  const calls: string[] = [];
  const responses: { id: string; ok: boolean; reason: string }[] = [];
  const prompts: string[] = [];
  on("session.id", () => ({ value: "sess-1" }));
  on("turn.start", (_$, e) => ({ turnId: e.turnId }));
  on("fs.list", () => ({ value: [{ name: `ui-request-sess-1-${id}.txt`, kind: "file", size: 1, mtimeMs: 0, isLink: false }] }));
  on("fs.exists", () => ({ value: true }));
  on("fs.read", () => ({ value: JSON.stringify({ id, operation: "periodic_recheck_collect", input: {}, expires: 99999999999 }) }));
  on("fs.write", (_$, e) => {
    if (e.path.includes("/ui-response-")) responses.push(JSON.parse(e.text));
    return { value: undefined };
  });
  on("tool.list", () => ({ value: ["CronList", "CronDelete"].map((name) => ({ name, description: name, mcp: false })) }));
  on("tool.check", (_$, e) => ({ decision: e.tool === "CronDelete" ? options.deleteDecision ?? "allow" : "allow" }));
  on("tool.call", { tool: "CronList" }, () => {
    calls.push("CronList");
    return { result: { jobs: [{ id: "common", prompt: COMMON_PROMPT }, { id: "obligation", prompt: COMMON_PROMPT.replace("</atk-auto>", "期限監視\n</atk-auto>") }] } };
  });
  on("tool.call", { tool: "CronDelete" }, (_$, e) => { calls.push(`CronDelete:${e.id}`); return { result: { id: e.id } }; });
  on("process.run", (_$, e) => {
    expect(e.argv.slice(-2)).toEqual(["wait-schedule", "--prompt-only"]);
    return { value: { exitCode: 0, stdout: options.promptOutput ?? JSON.stringify(COMMON_PROMPT), stderr: "", isStdoutTruncated: false, isStderrTruncated: false } };
  });
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  return { clock, calls, responses, prompts };
}

test("Stopの回収要求は共通promptのtaskだけを削除して応答する", async ($, on) => {
  const { clock, calls, responses, prompts } = collectRequest(on);
  await $.turn.start({ text: "作業", turnId: "t1" });
  await clock.advance(100);
  expect(calls).toEqual(["CronList", "CronDelete:common"]);
  expect(responses).toEqual([expect.objectContaining({ ok: true, reason: "" })]);
  expect(prompts).toEqual([]);
});

test("共通promptの取得に失敗した場合は定期再確認taskを保つ", async ($, on) => {
  const { clock, calls, responses } = collectRequest(on, { promptOutput: "broken" });
  await $.turn.start({ text: "作業", turnId: "t1" });
  await clock.advance(100);
  expect(calls).toEqual(["CronList"]);
  expect(responses[0]?.reason).toContain("共通promptの取得失敗");
});

test("Stopの回収要求で削除できなければ理由を応答へ返し、次のターンを始めない", async ($, on) => {
  const { clock, calls, responses, prompts } = collectRequest(on, { deleteDecision: "deny" });
  await $.turn.start({ text: "作業", turnId: "t1" });
  await clock.advance(100);
  expect(calls).toEqual(["CronList"]);
  expect(responses[0]?.reason).toContain("common: deny");
  expect(prompts).toEqual([]);
});

test("協調の終了要求はStopが許可した時だけ実行し、コマンドが戻っても終了後の表示のためexitingを残す", async ($, on) => {
  const { calls, writes } = engine(on, { completion: "approved" });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "CronList", "command:exit"]);
  expect(JSON.parse(writes.get(COMPLETION_PATH) ?? "{}").status).toBe("exiting");
});

test("協調の終了要求は/exitが例外になれば取り消す", async ($, on) => {
  const { calls, writes } = engine(on, { completion: "approved", exitThrows: true });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "CronList", "command:exit"]);
  expect(writes.get(COMPLETION_PATH)).toBe("{}");
});

test("協調の終了要求は同じターンのStopの許可が無い時に取り消す", async ($, on) => {
  const blocked = engine(on, { completion: "requested" });
  await $.turn.complete(MAIN_TURN);
  expect(blocked.calls).not.toContain("command:exit");
  expect(blocked.writes.get(COMPLETION_PATH)).toBe("{}");
});

test("協調の終了要求は中断した時に取り消す", async ($, on) => {
  const { calls, writes } = engine(on, { completion: "approved" });
  await $.turn.complete({ ...MAIN_TURN, isAborted: true });
  expect(calls).not.toContain("command:exit");
  expect(writes.get(COMPLETION_PATH)).toBe("{}");
});

test("協調の終了要求は無関係なセッション限りのcronを消さず取り消す", async ($, on) => {
  const { calls, writes } = engine(on, { completion: "approved", jobs: [{ id: "user-loop" }] });
  await $.turn.complete(MAIN_TURN);
  expect(calls).not.toContain("command:exit");
  expect(calls).not.toContain("CronDelete:user-loop");
  expect(writes.get(COMPLETION_PATH)).toBe("{}");
});

test("協調の終了要求は次のターン開始時に破棄し、遅い完了イベントで実行しない", async ($, on) => {
  const { calls, writes } = engine(on, { completion: "approved" });
  on("turn.start", (_$, e) => ({ turnId: e.turnId }));
  await $.turn.start({ text: "続けて", turnId: "t2" });
  await $.turn.complete(MAIN_TURN);
  expect(calls).not.toContain("command:exit");
  expect(writes.get(COMPLETION_PATH)).toBe("{}");
});

test("協調の終了要求はcron一覧を取得できなければ取り消す", async ($, on) => {
  const { calls, writes } = engine(on, { completion: "approved", listThrows: true });
  await $.turn.complete(MAIN_TURN);
  expect(calls).not.toContain("command:exit");
  expect(writes.get(COMPLETION_PATH)).toBe("{}");
});

test("協調の終了要求は次のturn.startより前でもユーザーの入力で取り消す", async ($, on) => {
  const { calls, writes } = engine(on, { completion: "approved", completionSurfaces: [] });
  const input: string[] = [];
  on("prompt.submit", (_$, e) => { input.push(e.text); return { text: e.text }; });
  await $.prompt.submit({ text: "作業を続けて", wait: false, origin: { kind: "composer" } });
  expect(input).toEqual(["作業を続けて"]);
  expect(writes.get(COMPLETION_PATH)).toBe("{}");
  await $.turn.complete(MAIN_TURN);
  expect(calls).not.toContain("command:exit");
  expect(writes.get(COMPLETION_PATH)).toBe("{}");
});

for (const command of ["Bash", "agents-server委譲"]) {
  test(`Stop許可後に${command}の待機を検出したら協調の終了を取り消す`, async ($, on) => {
    const { calls, writes } = engine(on, { completion: "approved" });
    on("state.get", { plugin: "agent-toolkit", key: "backgroundWaits" }, () => ({ value: { value: { task: { id: "task", command } }, version: 1 } }));
    await $.turn.complete(MAIN_TURN);
    expect(calls).not.toContain("command:exit");
    expect(writes.get(COMPLETION_PATH)).toBe("{}");
  });
}


for (const surfaces of [[], ["desktop"], ["terminal", "desktop"]] satisfies Options["completionSurfaces"][]) {
  test(`端末だけの対話画面でなければ協調の終了を取り消す: ${JSON.stringify(surfaces)}`, async ($, on) => {
    const { calls, writes } = engine(on, { completion: "approved", completionSurfaces: surfaces });
    await $.turn.complete(MAIN_TURN);
    expect(calls).toEqual([]);
    expect(writes.get(COMPLETION_PATH)).toBe("{}");
  });
}


const ROTATING = `rotation:${"e".repeat(32)}:waiting`;
const ROTATION_ENV = { AGENT_TOOLKIT_PROCESS_LOOP_SESSION: "1" };

for (const rotation of [false, true]) {
  test(`次の点検で未送達だけを再掲する: ${rotation ? "交代保留" : "Stop後の装着失敗"}`, async ($, on) => {
    const clock = mock.clock(on);
    const prompts: string[] = [];
    let attempts = 0;
    let toasts = 0;
    on("ui.toast", () => { toasts++; return { value: undefined }; });
    on("prompt.submit", (_$, e) => {
      if (++attempts === 1) throw new Error("試験: 通知の受け渡し失敗");
      prompts.push(e.text);
      return { text: "" };
    });
    const { calls, writes } = engine(on, {
      request: rotation ? ROTATING : "consumed",
      env: rotation ? ROTATION_ENV : undefined,
      rotationVerdict: rotation ? ROTATING : undefined,
      recheck: rotation ? undefined : "pending-background",
      decisions: { CronList: "ask" },
    });
    await $.turn.complete(MAIN_TURN);
    await clock.advance(1).catch(() => undefined);
    expect(attempts).toBe(1);
    expect(prompts).toEqual([]);
    for (let repeat = 0; repeat < 2; repeat++) {
      if (!rotation) writes.set(RECHECK_PATH, "pending-background");
      await $.turn.complete(MAIN_TURN);
      await clock.advance(1);
    }
    expect(calls).toEqual([]);
    expect(toasts).toBe(rotation ? 1 : 0);
    expect(attempts).toBe(2);
    expect(prompts).toHaveLength(1);
    expect(prompts[0]).toContain("CronList");
  });
}

test("交代は許可された空のCronListを再確認せず終了する", async ($, on) => {
  const { calls, writes } = engine(on, { request: ROTATING, env: ROTATION_ENV, rotationVerdict: ROTATING });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList", "command:exit"]);
  expect(writes.get(REQUEST_PATH)).toBe("consumed");
});

test("CronListの結果が遅着しても期限後に終了や回収をせず、保留を通知する", async ($, on) => {
  const clock = mock.clock(on);
  const prompts: string[] = [];
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  let markEntered!: () => void;
  let release!: () => void;
  const entered = new Promise<void>((resolve) => { markEntered = resolve; });
  const released = new Promise<void>((resolve) => { release = resolve; });
  const { calls, writes } = engine(on, {
    request: ROTATING, env: ROTATION_ENV, rotationVerdict: ROTATING,
    jobs: [{ id: "common", prompt: COMMON_PROMPT }],
    beforeList: async () => { markEntered(); await released; },
  });
  let finished = false;
  const completing = $.turn.complete(MAIN_TURN).then(() => { finished = true; });
  await entered;
  await clock.advance(90_000);
  const finishedBeforeResponse = finished;
  release();
  await completing;
  await clock.advance(1);
  expect(finishedBeforeResponse).toBe(true);
  expect(calls).not.toContain("CronDelete:common");
  expect(calls).not.toContain("command:exit");
  expect(writes.has(REQUEST_PATH)).toBe(false);
  expect(prompts).toHaveLength(1);
  expect(prompts[0]).toContain("CronList");
});

test("一覧の取得中にStopの証拠が変わった交代は、共通cronも削除しない", async ($, on) => {
  const { calls, writes } = engine(on, {
    request: ROTATING, env: ROTATION_ENV, rotationVerdict: ROTATING,
    jobs: [{ id: "common", prompt: COMMON_PROMPT }],
    beforeList: async () => { writes.set(ROTATION_VERDICT_PATH, "unknown"); },
  });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["CronList"]);
  expect(writes.has(REQUEST_PATH)).toBe(false);
});

test("CronListが許可保留の交代ではツールを呼ばず理由を通知する", async ($, on) => {
  const clock = mock.clock(on);
  const prompts: string[] = [];
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  const { calls, writes } = engine(on, {
    request: ROTATING, env: ROTATION_ENV, rotationVerdict: ROTATING, decisions: { CronList: "ask" },
  });
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1);
  expect(calls).toEqual([]);
  expect(writes.has(REQUEST_PATH)).toBe(false);
  expect(prompts).toHaveLength(1);
  expect(prompts[0]).toContain("CronList: ask");
});

for (const verdict of [undefined, "unknown", `rotation:${"a".repeat(32)}:waiting`]) {
  test(`交代には現行のStop証拠が必要: ${verdict}`, async ($, on) => {
    const { calls, writes } = engine(on, { request: ROTATING, env: ROTATION_ENV, rotationVerdict: verdict });
    await $.turn.complete(MAIN_TURN);
    expect(calls).not.toContain("command:exit");
    expect(writes.has(REQUEST_PATH)).toBe(false);
  });
}

for (const [verdict, shouldWarn] of [
  [`unknown:${ROTATING}`, true],
  [`unknown:${ROTATING}:99`, false],
  ["unknown", false],
] as const) {
  test(`現行のStopで一覧を読めない場合だけ再試行を案内する: ${verdict}`, async ($, on) => {
    const clock = mock.clock(on);
    const prompts: string[] = [];
    on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
    const { calls, writes } = engine(on, { request: ROTATING, env: ROTATION_ENV, rotationVerdict: verdict });
    await $.turn.complete(MAIN_TURN);
    await clock.advance(1);
    expect(calls).toEqual([]);
    expect(writes.has(REQUEST_PATH)).toBe(false);
    expect(prompts).toHaveLength(shouldWarn ? 1 : 0);
    if (shouldWarn) {
      expect(prompts[0]).toContain("ローカル作業の一覧");
      expect(prompts[0]).toContain("atk agents-exit-session");
    }
  });
}

test("交代中の別ターンの証拠を無効にし、現行の空状態が届いてから一度だけ終了する", async ($, on) => {
  const { calls, writes } = engine(on, { request: ROTATING, env: ROTATION_ENV, rotationVerdict: ROTATING });
  on("turn.start", (_$, e) => ({ turnId: e.turnId }));
  await $.turn.start({ text: "背景処理の完了", turnId: "t2" });
  await $.turn.complete(MAIN_TURN);
  await $.turn.complete({ ...MAIN_TURN, turnId: "t2" });
  expect(calls).not.toContain("command:exit");
  writes.set(ROTATION_VERDICT_PATH, ROTATING);
  await $.turn.complete({ ...MAIN_TURN, turnId: "t2" });
  expect(calls).not.toContain("command:exit");
  const current = writes.get(REQUEST_PATH);
  expect(current).toBe(`${ROTATING}:1`);
  writes.set(ROTATION_VERDICT_PATH, current!);
  await $.turn.complete({ ...MAIN_TURN, turnId: "t2" });
  await $.turn.complete({ ...MAIN_TURN, turnId: "t2" });
  expect(calls.filter((value) => value === "command:exit")).toEqual(["command:exit"]);
});

test("予約後の新しい入力で交代を取り消し、遅れて届くStop証拠を使わない", async ($, on) => {
  const { calls, writes } = engine(on, { request: ROTATING, env: ROTATION_ENV, rotationVerdict: ROTATING, completion: "requested" });
  on("prompt.submit", (_$, e) => ({ text: e.text }));
  await $.prompt.submit({ text: "続けて", wait: false, origin: { kind: "composer" } });
  await $.turn.complete(MAIN_TURN);
  expect(writes.get(REQUEST_PATH)).toBe("consumed");
  expect(calls).not.toContain("command:exit");
});

test("中断した交代とcron回収が拒否された交代は終了しない", async ($, on) => {
  const { calls, writes } = engine(on, {
    request: ROTATING, env: ROTATION_ENV, rotationVerdict: ROTATING, jobs: [{ id: "session-cron", prompt: COMMON_PROMPT }], decisions: { CronDelete: "deny" },
  });
  await $.turn.complete(MAIN_TURN);
  expect(calls).not.toContain("command:exit");
  expect(writes.has(REQUEST_PATH)).toBe(false);
  await $.turn.complete({ ...MAIN_TURN, isAborted: true });
  expect(writes.get(REQUEST_PATH)).toBe("consumed");
  expect(calls).not.toContain("command:exit");
});


for (const denied of ["CronList", "CronDelete"]) {
  test(`交代を保留した${denied}の拒否と次の操作を一度だけ知らせる`, async ($, on) => {
    const clock = mock.clock(on);
    const prompts: string[] = [];
    on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
    const { calls, checks, writes } = engine(on, {
      request: ROTATING, env: ROTATION_ENV, rotationVerdict: ROTATING,
      jobs: [{ id: "common", prompt: COMMON_PROMPT }], decisions: { [denied]: "deny" },
    });
    for (let repeat = 0; repeat < 2; repeat++) {
      await $.turn.complete(MAIN_TURN);
      await clock.advance(1);
    }
    expect(checks).toContain(denied);
    expect(calls).not.toContain("command:exit");
    expect(calls).not.toContain(denied === "CronList" ? denied : "CronDelete:common");
    expect(writes.has(REQUEST_PATH)).toBe(false);
    expect(prompts.length).toBe(1);
    expect(prompts[0]).toContain(denied === "CronList" ? "CronList: deny" : "common: deny");
    expect(prompts[0]).toContain("atk agents-exit-session");
  });
}
