import type { On } from "claude-code";
import { expect, test } from "claude-code/testing";

type Options = {
  completion?: string;
  completionSurfaces?: ("terminal" | "desktop")[];
  request?: string;
  exitThrows?: boolean;
  beforeWrite?: () => Promise<unknown>;
  input?: string[];
};

const REQUEST_PATH = "/home/tester/.claude/agent-toolkit-function-hooks/request-sess-1.txt";
const LAUNCH = "a".repeat(32);
const COMPLETION_PATH = `/home/tester/.claude/agent-toolkit-function-hooks/completion-exit-${LAUNCH}.txt`;

function engine(on: On, options: Options): { calls: string[]; writes: Map<string, string> } {
  const calls: string[] = [];
  const writes = new Map<string, string>();
  on("session.id", () => ({ value: "sess-1" }));
  on("session.surfaces", () => ({ value: options.completionSurfaces ?? ["terminal"] }));
  on("env.get", (_$, e) => ({
    value: e.name === "HOME" ? "/home/tester" :
      e.name === "AGENT_TOOLKIT_COMPLETION_LAUNCH_ID" && options.completion !== undefined ? LAUNCH : undefined,
  }));
  on("fs.exists", (_$, e) => ({
    value: e.path === COMPLETION_PATH && options.completion !== undefined,
  }));
  on("fs.read", (_$, e) => {
    if (e.path === COMPLETION_PATH && options.completion !== undefined) {
      return { value: writes.get(e.path) ?? JSON.stringify({ session: "sess-1", call: "tool-1", status: options.completion }) };
    }
    if (e.path !== REQUEST_PATH) {
      throw Object.assign(new Error(`ENOENT: ${e.path}`), { code: "ENOENT" });
    }
    return { value: writes.get(e.path) ?? options.request ?? "consumed" };
  });
  on("fs.write", async (_$, e) => {
    const late = options.beforeWrite;
    options.beforeWrite = undefined;
    await late?.();
    writes.set(e.path, e.text);
    return { value: undefined };
  });
  on("command.run", (_$, e) => {
    calls.push(`command:${e.command}`);
    if (options.exitThrows) throw new Error("exit failed");
    return {};
  });
  on("turn.complete", (_$, e) => ({ text: e.answer }));
  on("prompt.submit", (_$, e) => { options.input?.push(e.text); return { text: e.text }; });
  on("ui.toast", (_$, e) => { calls.push(`toast:${e.text}`); return { value: undefined }; });
  return { calls, writes };
}

const MAIN_TURN = { answer: "", durationMs: 0, isAborted: false, turnId: "t1", reason: "answer" as const };

test("終了要求があれば要求を消費済みにして/exitを実行する", async ($, on) => {
  const { calls, writes } = engine(on, { request: "requested" });
  await $.turn.complete(MAIN_TURN);
  expect(calls).toEqual(["command:exit"]);
  expect(writes.get(REQUEST_PATH)).toBe("consumed");
});

const EXIT_CANCELLED = "toast:セッションの自動終了を取り消しました。";

test("終了要求の後にターンを中断したら、終了を取り消して画面に示す", async ($, on) => {
  const { calls, writes } = engine(on, { request: "requested" });
  await $.turn.complete({ ...MAIN_TURN, isAborted: true });
  expect(calls).toEqual([EXIT_CANCELLED]);
  expect(writes.get(REQUEST_PATH)).toBe("consumed");
});

for (const kind of ["composer", "bridge", "sdk", "peer-send-message"] as const) {
  test(`終了要求の後に${kind}から入力が届いたら、終了を取り消して入力を扱う`, async ($, on) => {
    const { calls, writes } = engine(on, { request: "requested" });
    await $.prompt.submit({ text: "続きの指示", wait: false, origin: { kind } });
    expect(calls).toEqual([EXIT_CANCELLED]);
    expect(writes.get(REQUEST_PATH)).toBe("consumed");
    await $.turn.complete(MAIN_TURN);
    expect(calls).toEqual([EXIT_CANCELLED]);
  });
}

test("終了を判定している間に入力が届いても、/exitを呼ばない", async ($, on) => {
  const beforeWrite = () => $.prompt.submit({ text: "続きの指示", wait: false, origin: { kind: "composer" } });
  const { calls } = engine(on, { request: "requested", beforeWrite });
  await $.turn.complete(MAIN_TURN);
  expect(calls).not.toContain("command:exit");
});

for (const kind of ["task-notification", "scheduled-trigger"] as const) {
  test(`終了要求の後の${kind}では終了を取り消さない`, async ($, on) => {
    const { calls } = engine(on, { request: "requested" });
    await $.prompt.submit({ text: "処理が終わった", wait: false, origin: { kind } });
    await $.turn.complete(MAIN_TURN);
    expect(calls).toEqual(["command:exit"]);
  });
}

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
  const input: string[] = [];
  const { calls, writes } = engine(on, { completion: "approved", completionSurfaces: [], input });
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

for (const reserved of [true, "resume"] as const) {
  test(`圧縮の予約中は協調の終了を取り消す: ${String(reserved)}`, async ($, on) => {
    const { calls, writes } = engine(on, { completion: "approved" });
    on("state.get", { plugin: "agent-toolkit", key: "compactRequested" }, () => ({ value: { value: reserved, version: 1 } }));
    await $.turn.complete(MAIN_TURN);
    expect(calls).not.toContain("command:exit");
    expect(writes.get(COMPLETION_PATH)).toBe("{}");
  });
}
