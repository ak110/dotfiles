import type { On } from "claude-code";
import { expect, mock, test, type Engine } from "claude-code/testing";

const KEY = "fixture-" + "k7Qz".repeat(8);
const MARKER = "[伏せた秘匿値: MYCORP_API_KEY]";

const TOKEN = "corpt_" + "A1b2C3d4".repeat(5);
const BLOCK = `<<${"MIIEvQ".repeat(8)}>>`;
const GENERAL = JSON.stringify({
  minimumLength: 8,
  blocks: [{ marker: "[伏せた秘匿値: 形A]", source: "<<[A-Za-z]+>>" }],
  patterns: [{ marker: "[伏せた秘匿値: 形B]", source: "corpt_[A-Za-z0-9]{36,}" }],
});

type Run = { exitCode?: number; stdout?: string; isStdoutTruncated?: boolean };

function catalog(values: string[], extra: object = {}): string {
  return JSON.stringify({
    minimumLength: 8, blocks: [], patterns: [], problems: [],
    values: values.map((value) => ({ marker: MARKER, value })), ...extra,
  });
}

function engine(on: On, run: () => Run, general: string = GENERAL) {
  const clock = mock.clock(on);
  const stored: unknown[] = [];
  const toasts: string[] = [];
  const calls = { count: 0 };
  const session = { id: "s1" };
  on("session.id", () => ({ value: session.id }));
  on("process.run", (_$, e) => {
    calls.count++;
    expect(e.argv.at(-1)).toMatch("skills/atk-mode/scripts/secret_catalog.py");
    return { value: { exitCode: 0, stdout: "", stderr: "", isStdoutTruncated: false, isStderrTruncated: false, ...run() } };
  });
  on("fs.read", (_$, e) => {
    expect(e.path).toMatch("/hooks/secret_patterns.json");
    return { value: general };
  });
  on("ui.toast", (_$, e) => { toasts.push(e.text); return { value: undefined }; });
  on("session.append", (_$, e, next) => { stored.push(e.message.content); return next(e); });
  return { clock, stored, toasts, calls, session };
}

let sequence = 0;

function append($: Engine, text: string, isError = false, agentId?: string) {
  sequence++;
  return $.session.append({
    ...(agentId ? { agentId } : {}),
    door: "tool-result", origin: { kind: "tool", tool: "Bash" }, uuid: `00000000-0000-4000-8000-${String(sequence).padStart(12, "0")}`,
    message: { type: "user", content: [{ type: "tool_result", tool_use_id: `tool-${sequence}`, is_error: isError, content: text }] },
  });
}

for (const isError of [false, true]) {
  test(`ツール結果の値を会話へ入る前に印へ置き換える: 失敗=${isError}`, async ($, on) => {
    const { stored } = engine(on, () => ({ stdout: catalog([KEY]) }));
    await append($, `Exit code 1\nkey=${KEY}\n`, isError);
    expect(JSON.stringify(stored)).not.toContain(KEY);
    expect(JSON.stringify(stored)).toContain(`key=${MARKER}`);
  });
}

test("値を含まない結果と画像のデータは変えず、一覧の読み直しは1分に1回にする", async ($, on) => {
  const { clock, stored, calls } = engine(on, () => ({ stdout: catalog([KEY]) }));
  await append($, "ordinary output");
  const image = [{ type: "tool_result", tool_use_id: "image", content: [{ type: "image", source: { type: "base64", media_type: "image/png", data: KEY } }] }];
  await $.session.append({
    door: "tool-result", origin: { kind: "tool", tool: "Read" }, uuid: "00000000-0000-4000-9000-000000000001",
    message: { type: "user", content: image },
  });
  expect(JSON.stringify(stored[0])).toContain("ordinary output");
  expect(stored[1]).toEqual(image);
  await clock.advance(59_000);
  await append($, "within a minute");
  expect(calls.count).toBe(1);
});

test("登録した値は1分以内に伏せる", async ($, on) => {
  let values: string[] = [];
  const { clock, stored } = engine(on, () => ({ stdout: catalog(values) }));
  await append($, KEY);
  expect(JSON.stringify(stored.at(-1))).toContain(KEY);
  values = [KEY];
  await clock.advance(60_000);
  await append($, KEY);
  expect(JSON.stringify(stored.at(-1))).not.toContain(KEY);
});

for (const [name, run] of Object.entries<Run>({
  exit: { exitCode: 1 }, truncated: { stdout: catalog([KEY]), isStdoutTruncated: true }, broken: { stdout: KEY },
})) {
  test(`一覧を作れない時は結果を通し、伏せていないことを担当へ1回だけ知らせる: ${name}`, async ($, on) => {
    const { stored, toasts } = engine(on, () => run);
    await append($, `key=${KEY}\n${TOKEN}\n${BLOCK}`);
    await append($, `key=${KEY}`);
    const [first, second] = stored.map((content) => JSON.stringify(content));
    expect(first).toContain(`key=${KEY}`);
    expect(first).toMatch(/redact-secrets[\s\S]*ほぼ元のまま[\s\S]*次の操作: /);
    expect(first).not.toContain(TOKEN);
    expect(first).not.toContain("MIIEvQ");
    expect(second).toContain(`key=${KEY}`);
    expect(second).not.toContain("redact-secrets");
    expect(toasts.length).toBe(1);
    expect(toasts[0]).not.toContain(KEY);
  });
}

test("一覧を作れない間の知らせは、担当の会話ごとに届く", async ($, on) => {
  const { stored, toasts } = engine(on, () => ({ exitCode: 1 }));
  for (const agentId of [undefined, "a1", "a1", undefined]) await append($, "output", false, agentId);
  expect(stored.map((content) => JSON.stringify(content).includes("redact-secrets"))).toEqual([true, true, false, false]);
  expect(toasts.length).toBe(1);
});

test("新しい会話を始めた後は、前の会話へ届いた知らせも届け直す", async ($, on) => {
  const { stored, toasts, session } = engine(on, () => ({ exitCode: 1 }));
  await append($, "output");
  session.id = "s2";
  for (const text of ["output", "output"]) await append($, text);
  expect(stored.map((content) => JSON.stringify(content).includes("redact-secrets"))).toEqual([true, true, false]);
  expect(toasts.length).toBe(2);
});

test("一覧を作れない間は次の結果で作り直し、作れたらすぐに伏せる", async ($, on) => {
  let run: Run = { exitCode: 1 };
  const { stored } = engine(on, () => run);
  await append($, KEY);
  run = { stdout: catalog([KEY]) };
  await append($, KEY);
  expect(JSON.stringify(stored.at(-1))).toContain(MARKER);
  expect(JSON.stringify(stored.at(-1))).not.toContain(KEY);
  expect(JSON.stringify(stored.at(-1))).not.toContain("redact-secrets");
});

test("決まった形の定義も読めない時は、何も伏せていないと知らせる", async ($, on) => {
  const { stored } = engine(on, () => ({ exitCode: 1 }), "壊れた定義");
  await append($, TOKEN);
  expect(JSON.stringify(stored)).toContain(TOKEN);
  expect(JSON.stringify(stored)).toContain("伏せずに、元のまま");
});

test("画像を含む結果にも、文章の区切りを足して知らせる", async ($, on) => {
  const { stored } = engine(on, () => ({ exitCode: 1 }));
  const image = { type: "image" as const, source: { type: "base64" as const, media_type: "image/png" as const, data: KEY } };
  await $.session.append({
    door: "tool-result", origin: { kind: "tool", tool: "Read" }, uuid: "00000000-0000-4000-9000-000000000002",
    message: { type: "user", content: [{ type: "tool_result", tool_use_id: "image", content: [image] }] },
  });
  const [{ content }] = stored[0] as [{ content: { type: string }[] }];
  expect(content[0]).toEqual(image);
  expect(content[1]?.type).toBe("text");
});

test("一覧の更新に失敗しても、前に読めた一覧で伏せ続ける", async ($, on) => {
  let run: Run = { stdout: catalog([KEY]) };
  const { clock, stored, toasts } = engine(on, () => run);
  await append($, KEY);
  run = { exitCode: 1 };
  await clock.advance(60_000);
  await append($, KEY);
  expect(JSON.stringify(stored.at(-1))).not.toContain(KEY);
  expect(toasts.length).toBe(1);
  expect(toasts[0]).toMatch(/前に作れた一覧で伏せ続ける[\s\S]*次の操作: /);
  expect(JSON.stringify(stored.at(-1))).toContain("前に作れた一覧で伏せ続ける");
});

test("JavaScriptで読めない正規表現が1つあっても、残りを伏せて名前を知らせる", async ($, on) => {
  const patterns = [{ marker: "[伏せた秘匿値: 社内の形]", source: "(?<=a)+b" }, { marker: "[伏せた秘匿値: 別の形]", source: "corp_[a-z]{8}" }];
  const { stored, toasts } = engine(on, () => ({ stdout: catalog([KEY], { patterns }) }));
  await append($, `${KEY} corp_abcdefgh`);
  expect(JSON.stringify(stored)).toContain(`${MARKER} [伏せた秘匿値: 別の形]`);
  expect(toasts.length).toBe(1);
  expect(toasts[0]).toMatch(/社内の形[\s\S]*次の操作: /);
  expect(JSON.stringify(stored)).toContain("一覧の一部を作れなかった");
});
