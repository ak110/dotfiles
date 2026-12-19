import type { On } from "claude-code";
import { expect, mock, test, type Engine } from "claude-code/testing";

const KEY = "fixture-" + "k7Qz".repeat(8);
const MARKER = "[伏せた秘匿値: MYCORP_API_KEY]";

type Run = { exitCode?: number; stdout?: string; isStdoutTruncated?: boolean };

function catalog(values: string[], extra: object = {}): string {
  return JSON.stringify({
    minimumLength: 8, blocks: [], patterns: [], problems: [],
    values: values.map((value) => ({ marker: MARKER, value })), ...extra,
  });
}

function engine(on: On, run: () => Run) {
  const clock = mock.clock(on);
  const stored: unknown[] = [];
  const toasts: string[] = [];
  const calls = { count: 0 };
  on("process.run", (_$, e) => {
    calls.count++;
    expect(e.argv.at(-1)).toMatch("skills/atk-mode/scripts/secret_catalog.py");
    return { value: { exitCode: 0, stdout: "", stderr: "", isStdoutTruncated: false, isStderrTruncated: false, ...run() } };
  });
  on("ui.toast", (_$, e) => { toasts.push(e.text); return { value: undefined }; });
  on("session.append", (_$, e, next) => { stored.push(e.message.content); return next(e); });
  return { clock, stored, toasts, calls };
}

let sequence = 0;

function append($: Engine, text: string, isError = false) {
  sequence++;
  return $.session.append({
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
  test(`一覧を作れない時は結果を通し、働いていないことを1回だけ知らせる: ${name}`, async ($, on) => {
    const { clock, stored, toasts } = engine(on, () => run);
    await append($, `key=${KEY}`);
    await clock.advance(60_000);
    await append($, `key=${KEY}`);
    expect(JSON.stringify(stored.at(-1))).toContain(KEY);
    expect(toasts.length).toBe(1);
    expect(toasts[0]).toContain("働いていない");
    expect(toasts[0]).toContain("次の操作: ");
    expect(toasts[0]).not.toContain(KEY);
  });
}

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
});

test("JavaScriptで読めない正規表現が1つあっても、残りを伏せて名前を知らせる", async ($, on) => {
  const patterns = [{ marker: "[伏せた秘匿値: 社内の形]", source: "(?<=a)+b" }, { marker: "[伏せた秘匿値: 別の形]", source: "corp_[a-z]{8}" }];
  const { stored, toasts } = engine(on, () => ({ stdout: catalog([KEY], { patterns }) }));
  await append($, `${KEY} corp_abcdefgh`);
  expect(JSON.stringify(stored)).toContain(`${MARKER} [伏せた秘匿値: 別の形]`);
  expect(toasts.length).toBe(1);
  expect(toasts[0]).toMatch(/社内の形[\s\S]*次の操作: /);
});
