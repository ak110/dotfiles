import type { On } from "claude-code";
import { expect, mock, test } from "claude-code/testing";

// 終了要求を受けた`turn.complete`が`/exit`を実行し、交代と協調の終了をStopの証拠で判定することを検証する。

type Options = {
  completion?: string;
  completionSurfaces?: ("terminal" | "desktop")[];
  request?: string;
  rotationVerdict?: string;
  env?: Record<string, string>;
  exitThrows?: boolean;
};

const REQUEST_PATH = "/home/tester/.claude/agent-toolkit-function-hooks/request-sess-1.txt";
const ROTATION_VERDICT_PATH = "/home/tester/.claude/agent-toolkit-function-hooks/rotation-verdict-sess-1.txt";
const LAUNCH = "a".repeat(32);
const COMPLETION_PATH = `/home/tester/.claude/agent-toolkit-function-hooks/completion-exit-${LAUNCH}.txt`;

function engine(on: On, options: Options): { calls: string[]; writes: Map<string, string> } {
  const calls: string[] = [];
  const writes = new Map<string, string>();
  on("session.id", () => ({ value: "sess-1" }));
  if (options.completion !== undefined) {
    on("session.surfaces", () => ({ value: options.completionSurfaces ?? ["terminal"] }));
  }
  on("env.get", (_$, e) => ({
    value: e.name === "HOME" ? "/home/tester" :
      e.name === "AGENT_TOOLKIT_COMPLETION_LAUNCH_ID" && options.completion !== undefined ? LAUNCH : options.env?.[e.name],
  }));
  on("fs.exists", (_$, e) => ({
    value: e.path === COMPLETION_PATH ? options.completion !== undefined :
      e.path === ROTATION_VERDICT_PATH && (writes.has(e.path) || options.rotationVerdict !== undefined),
  }));
  on("fs.read", (_$, e) => {
    if (e.path === COMPLETION_PATH && options.completion !== undefined) {
      return { value: writes.get(e.path) ?? JSON.stringify({ session: "sess-1", call: "tool-1", status: options.completion }) };
    }
    if (e.path === ROTATION_VERDICT_PATH && (writes.has(e.path) || options.rotationVerdict !== undefined)) {
      return { value: writes.get(e.path) ?? options.rotationVerdict! };
    }
    if (e.path !== REQUEST_PATH) {
      throw Object.assign(new Error(`ENOENT: ${e.path}`), { code: "ENOENT" });
    }
    return { value: writes.get(e.path) ?? options.request ?? "consumed" };
  });
  on("fs.write", (_$, e) => {
    writes.set(e.path, e.text);
    return { value: undefined };
  });
  on("command.run", (_$, e) => {
    calls.push(`command:${e.command}`);
    if (options.exitThrows) throw new Error("exit failed");
    return {};
  });
  on("turn.complete", (_$, e) => ({ text: e.answer }));
  return { calls, writes };
}

const MAIN_TURN = { answer: "", durationMs: 0, isAborted: false, turnId: "t1", reason: "answer" as const };

test("終了要求があれば要求を消費済みにして/exitを実行する", async ($, on) => {
  const { calls, writes } = engine(on, { request: "requested" });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["command:exit"]);
  expect(writes.get(REQUEST_PATH)).toBe("consumed");
});

test("終了要求がrequestedでなければ/exitを呼ばない", async ($, on) => {
  const { calls } = engine(on, { request: "consumed" });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual([]);
});

test("協調の終了要求はStopが許可した時だけ実行し、コマンドが戻っても終了後の表示のためexitingを残す", async ($, on) => {
  const { calls, writes } = engine(on, { completion: "approved" });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["command:exit"]);
  expect(JSON.parse(writes.get(COMPLETION_PATH) ?? "{}").status).toBe("exiting");
});

test("協調の終了要求は/exitが例外になれば取り消す", async ($, on) => {
  const { calls, writes } = engine(on, { completion: "approved", exitThrows: true });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["command:exit"]);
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

test("協調の終了要求は次のターン開始時に破棄し、遅い完了イベントで実行しない", async ($, on) => {
  const { calls, writes } = engine(on, { completion: "approved" });
  on("turn.start", (_$, e) => ({ turnId: e.turnId }));
  await $.turn.start({ text: "続けて", turnId: "t2" });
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

test("交代保留の案内は受け渡しに失敗した時だけ次の点検で再掲する", async ($, on) => {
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
  const { calls } = engine(on, { request: ROTATING, env: ROTATION_ENV, rotationVerdict: `unknown:${ROTATING}` });
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1).catch(() => undefined);
  expect(attempts).toBe(1);
  expect(prompts).toEqual([]);
  for (let repeat = 0; repeat < 2; repeat++) {
    await $.turn.complete(MAIN_TURN);
    await clock.advance(1);
  }
  expect(calls).toEqual([]);
  expect(toasts).toBe(1);
  expect(attempts).toBe(2);
  expect(prompts).toHaveLength(1);
  expect(prompts[0]).toContain("ローカル作業の一覧");
});

test("交代は現行のStop証拠があれば終了する", async ($, on) => {
  const { calls, writes } = engine(on, { request: ROTATING, env: ROTATION_ENV, rotationVerdict: ROTATING });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["command:exit"]);
  expect(writes.get(REQUEST_PATH)).toBe("consumed");
});

test("交代はセッション限りのcron taskが残ると要求を消費せず、理由をモデルへ示す", async ($, on) => {
  const clock = mock.clock(on);
  const prompts: string[] = [];
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  const { calls, writes } = engine(on, { request: ROTATING, env: ROTATION_ENV, rotationVerdict: `crons:${ROTATING}` });
  await $.turn.complete(MAIN_TURN);
  await clock.advance(1);
  expect(calls).toEqual([]);
  expect(writes.has(REQUEST_PATH)).toBe(false);
  expect(prompts).toHaveLength(1);
  expect(prompts[0]).toContain("CronDelete");
});

for (const [verdict, reason] of [
  [undefined, "rotation-verdict"],
  ["unknown", "ローカルのバックグラウンドタスク"],
  [`rotation:${"a".repeat(32)}:waiting`, "rotation-verdict"],
] as const) {
  test(`交代には現行のStop証拠が必要で、届かないまま止まれば一度だけ理由を示す: ${verdict}`, async ($, on) => {
    const clock = mock.clock(on);
    const prompts: string[] = [];
    on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
    const { calls, writes } = engine(on, { request: ROTATING, env: ROTATION_ENV, rotationVerdict: verdict });
    await $.turn.complete(MAIN_TURN);
    await clock.advance(1);
    expect(calls).not.toContain("command:exit");
    expect(writes.has(REQUEST_PATH)).toBe(false);
    expect(prompts).toEqual([]);
    await clock.advance(10_000);
    expect(calls).not.toContain("command:exit");
    expect(writes.has(REQUEST_PATH)).toBe(false);
    expect(prompts).toHaveLength(1);
    expect(prompts[0]).toContain(reason);
    expect(prompts[0]).toContain("atk agents-exit-session");
  });
}

test("完了イベントより遅れて届いたStop証拠でも一度だけ終了する", async ($, on) => {
  const clock = mock.clock(on);
  const prompts: string[] = [];
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  const { calls, writes } = engine(on, { request: ROTATING, env: ROTATION_ENV });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual([]);
  writes.set(ROTATION_VERDICT_PATH, ROTATING);
  await clock.advance(10_000);
  expect(calls).toEqual(["command:exit"]);
  expect(writes.get(REQUEST_PATH)).toBe("consumed");
  expect(prompts).toEqual([]);
});

test("Stop証拠を待つ間に新しい入力があれば、照合し直さず理由も示さない", async ($, on) => {
  const clock = mock.clock(on);
  const prompts: string[] = [];
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: e.text }; });
  on("session.surfaces", () => ({ value: ["terminal"] }));
  const { calls, writes } = engine(on, { request: ROTATING, env: ROTATION_ENV });
  await $.turn.complete(MAIN_TURN);
  await $.prompt.submit({ text: "続けて", wait: false, origin: { kind: "composer" } });
  writes.set(ROTATION_VERDICT_PATH, ROTATING);
  await clock.advance(10_000);
  expect(calls).toEqual([]);
  expect(prompts).toEqual(["続けて"]);
});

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
  mock.clock(on);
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

test("中断した交代は終了せず、要求を消費済みにする", async ($, on) => {
  const { calls, writes } = engine(on, { request: ROTATING, env: ROTATION_ENV, rotationVerdict: ROTATING });
  await $.turn.complete({ ...MAIN_TURN, isAborted: true });
  expect(writes.get(REQUEST_PATH)).toBe("consumed");
  expect(calls).not.toContain("command:exit");
});
