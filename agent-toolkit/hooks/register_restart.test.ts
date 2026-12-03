import { expect, mock, test } from "claude-code/testing";

test("受理が終わるまで再開記録を送出中に保ち、一度だけ続行する", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  let record = JSON.stringify({ phase: "pending", waits: [{ id: "old-wait", command: "atk agents wait" }] });
  const prompts: string[] = [];
  on("session.start", (_$, e) => ({ cwd: e.cwd }));
  on("session.id", () => ({ value: "restart-main" }));
  on("command.register", (_$, e) => ({ value: { command: e.name } }));
  on("fs.read", (_$, e) => ({ value: e.path.endsWith("/restart-restart-main.txt") ? record : "consumed" }));
  on("fs.write", (_$, e) => { if (e.path.endsWith("/restart-restart-main.txt")) record = e.text; return { value: undefined }; });
  on("prompt.submit", (_$, e) => {
    expect(JSON.parse(record).phase).toBe("submitting");
    prompts.push(e.text);
    return { text: "" };
  });
  await $.session.start({ cwd: "/work", surface: null, isInteractive: true });
  await clock.advance(0);
  await $.session.start({ cwd: "/work", surface: null, isInteractive: true });
  await clock.advance(0);
  expect(prompts.length).toBe(1);
  expect(prompts[0]).toContain('<atk-auto source="runtime-restart" kind="notice">');
  expect(prompts[0]).toContain("old-wait");
  expect(prompts[0]).toContain("引数なしのatk agents waitを背景で発行し直し");
  expect(JSON.parse(record)).toEqual({ phase: "resumed", waits: [{ id: "old-wait", command: "atk agents wait" }] });
});

test("モデルへの送出前に再開印を保存できなければ、元の予約から起動し直せる", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  let record = JSON.stringify({ phase: "pending", waits: [{ id: "old-wait", command: "atk agents wait" }] });
  let failWrite = true;
  const prompts: string[] = [];
  on("session.start", (_$, e) => ({ cwd: e.cwd }));
  on("session.id", () => ({ value: "restart-main" }));
  on("command.register", (_$, e) => ({ value: { command: e.name } }));
  on("fs.read", (_$, e) => ({ value: e.path.endsWith("/restart-restart-main.txt") ? record : "consumed" }));
  on("fs.write", (_$, e) => {
    if (e.path.endsWith("/restart-restart-main.txt")) {
      if (failWrite) throw new Error("試験用: 再開印を書き込めない");
      record = e.text;
    }
    return { value: undefined };
  });
  on("prompt.submit", (_$, e) => { prompts.push(e.text); return { text: "" }; });
  const start = () => $.session.start({ cwd: "/work", surface: null, isInteractive: true });
  await start();
  await clock.advance(0);
  expect(prompts).toEqual([]);
  expect(JSON.parse(record).phase).toBe("pending");
  failWrite = false;
  await start();
  await clock.advance(0);
  expect(prompts.length).toBe(1);
  expect(prompts[0]).toContain("old-wait");
  expect(JSON.parse(record).phase).toBe("resumed");
});

test("旧続行の受理が遅れても、新しい再開印と停止済みwaitを保持する", async ($, on) => {
  mock.env(on, { HOME: "/home/tester" });
  const clock = mock.clock(on);
  const recordPath = "/restart-restart-main.txt";
  const previous = { phase: "pending", operationId: "old", waits: [{ id: "old", command: "atk agents wait" }] };
  const newer = { phase: "pending", operationId: "new", waits: [{ id: "new", command: "atk agents wait" }] };
  let record = JSON.stringify(previous);
  let release!: () => void;
  let entered!: () => void;
  const accepted = new Promise<void>((resolve) => { release = resolve; });
  const started = new Promise<void>((resolve) => { entered = resolve; });
  const prompts: string[] = [];
  on("session.start", (_$, e) => ({ cwd: e.cwd }));
  on("session.id", () => ({ value: "restart-main" }));
  on("command.register", (_$, e) => ({ value: { command: e.name } }));
  on("fs.read", (_$, e) => ({ value: e.path.endsWith(recordPath) ? record : "consumed" }));
  on("fs.write", (_$, e) => { if (e.path.endsWith(recordPath)) record = e.text; return { value: undefined }; });
  on("prompt.submit", async (_$, e) => {
    prompts.push(e.text);
    if (prompts.length === 1) {
      entered();
      await accepted;
    }
    return { text: "" };
  });
  const start = () => $.session.start({ cwd: "/work", surface: null, isInteractive: true });
  await start();
  const tick = clock.advance(0);
  await started;
  record = JSON.stringify(newer);
  release();
  await tick;
  expect(JSON.parse(record)).toEqual(newer);
  await start();
  await clock.advance(0);
  expect(prompts.length).toBe(2);
  expect(prompts[1]).toContain('"id":"new"');
  expect(JSON.parse(record)).toEqual({ ...newer, phase: "resumed" });
});
