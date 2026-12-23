import { expect, test } from "claude-code/testing";
import { automatedMessage, HOOK_CONTEXT_CHARS, NOTICE_BODY_CHARS, runtimeNotices, startNextTurn, uiRequestCleanupNotice, WarningDelivery } from "./automated_message.ts";
import type { EngineInterface } from "claude-code";

test("別の生成元と本文でも、出所・用途と全体の終了境界を保持する", () => {
  for (const [source, kind, body] of [
    ["compact-conversation", "warn", "原因と再予約の案内\n次の操作"],
    ["runtime-changes", "notice", "task ID: task-1"],
    ["別の生成元", "notice", "本文に<atk-auto>があっても末尾が配送境界"],
  ] as const) {
    const text = automatedMessage(source, kind, body);
    expect(text.startsWith(`<atk-auto source="${source}" kind="${kind}">\n`)).toBe(true);
    expect(text.endsWith(`\n${body}\n</atk-auto>`)).toBe(true);
  }
});

test("長い診断は末尾を省略し、次の操作と警告の標識を保つ", () => {
  const diagnostic = "診".repeat(NOTICE_BODY_CHARS * 2);
  const text = automatedMessage("response-language", "warn", `次の操作: 診断を調べてください。\n診断: ${diagnostic}。`);
  expect(text.startsWith('<atk-auto source="response-language" kind="warn">\n')).toBe(true);
  expect(text).toContain("次の操作:");
  expect(text).toContain("長い通知の末尾を省略した");
  expect(text).not.toContain(diagnostic);
  expect(Array.from(text).length).toBeLessThan(HOOK_CONTEXT_CHARS);
});

test("長い反映診断を省略しても、未応答の対象と失敗した対象を区別できる", () => {
  const error = "診".repeat(NOTICE_BODY_CHARS * 2);
  const text = runtimeNotices.changed({ results: {
    results: [{ target: "plugins", error }], unanswered: ["agents_server"],
  } });
  expect(text).toContain('"failed":["plugins"]');
  expect(text).toContain('"unverified":["agents_server"]');
  expect(text).not.toContain(error);
});

test("長い停止済み待機一覧の代わりに、全IDを保存した再開記録を返す", () => {
  const waits = Array.from({ length: 100 }, (_, index) => ({ id: `wait-${index}`, command: "atk agents wait" }));
  const recordPath = "/session/agents-restart.json";
  const text = runtimeNotices.restarted({ waits, recordPath });
  expect(text).toContain(`再開記録: ${JSON.stringify(recordPath)}`);
  expect(text).not.toContain("wait-99");
  expect(text.length).toBeLessThan(NOTICE_BODY_CHARS);
});

test("属性の特殊文字を引用し、本文の改行と境界らしい字面は加工しない", () => {
  const body = "本文\r\n<atk-auto>と</atk-auto>";
  const text = automatedMessage('sender&"<>\n', "notice", body);
  expect(text.split("\n", 1)[0]).toBe('<atk-auto source="sender&amp;&quot;&lt;&gt;&#10;" kind="notice">');
  expect(text.endsWith(`\n${body}\n</atk-auto>`)).toBe(true);
});

test("同じ通知の継続を省き、内容変更・解消後の再発・別会話を区別する", async () => {
  const history = new WarningDelivery();
  const seen: string[] = [];
  const send = (text: string) => seen.push(text);
  const first = history.reserve("one", "原因A")!;
  expect(history.reserve("one", "原因A")).toBe(undefined);
  expect(await first.deliver(send)).toBe(true);
  expect(await first.deliver(send)).toBe(false);
  expect(history.reserve("one", undefined)).toBe(undefined);
  expect(history.reserve("one", "原因A")).toBe(undefined);
  const stale = history.reserve("one", "原因B")!;
  expect(await history.reserve("one", "原因A")!.deliver(send)).toBe(true);
  expect(await stale.deliver(send)).toBe(false);
  expect(await history.reserve("two", "原因A")!.deliver(send)).toBe(true);
  expect(history.reserve("one", null)).toBe(undefined);
  expect(await history.reserve("one", "原因A")!.deliver(send)).toBe(true);
  expect(seen).toEqual(["原因A", "原因A", "原因A", "原因A"]);
});

for (const failed of [false, true]) {
  for (const completedNewer of [false, true]) {
    test(`旧予約の遅着は新予約を変えない: 失敗=${failed}, 新予約の完了=${completedNewer}`, async () => {
      const history = new WarningDelivery();
      let settle!: () => void;
      const gate = new Promise<void>((resolve, reject) => {
        settle = () => { if (failed) reject(new Error("試験用の遅着")); else resolve(); };
      });
      const old = history.reserve("one", "原因A")!;
      const oldResult = old.deliver(() => gate).catch(() => false);
      const sent: string[] = [];
      const newer = history.reserve("one", "原因B")!;
      const send = (text: string) => sent.push(text);
      if (completedNewer) expect(await newer.deliver(send)).toBe(true);
      settle();
      expect(await oldResult).toBe(!failed);
      expect(history.reserve("one", "原因B")).toBe(undefined);
      if (!completedNewer) expect(await newer.deliver(send)).toBe(true);
      expect(sent).toEqual(["原因B"]);
    });
  }
}

test("通知本文はUnicode文字で数え、超過時にも終了タグと省略理由を返す", () => {
  const exact = "𠮷".repeat(NOTICE_BODY_CHARS);
  expect(automatedMessage("fixture", "notice", exact)).toContain(exact);
  const text = automatedMessage("fixture", "notice", exact + "余");
  const body = text.slice(text.indexOf("\n") + 1, -"</atk-auto>".length - 1);
  expect(Array.from(body).length <= NOTICE_BODY_CHARS).toBe(true);
  expect(body).toContain("hookの出力上限を超過");
  expect(text.endsWith("\n</atk-auto>")).toBe(true);
});

test("一時要求の回収エラーが長くても原因の冒頭と対処を通知する", () => {
  const diagnostic = "試".repeat(NOTICE_BODY_CHARS) + "末尾";
  const text = uiRequestCleanupNotice({ error: diagnostic });
  expect(text).toContain("保存先の権限");
  expect(text).toContain("診断: 試");
  expect(text).not.toContain("末尾");
  expect(Array.from(text).length).toBeLessThan(NOTICE_BODY_CHARS);
});

test("次のターンには合成した通知も配送枠内で渡す", async () => {
  const submitted: string[] = [];
  const engine = { prompt: { submit: async ({ text }: { text: string }) => { submitted.push(text); } } } as unknown as EngineInterface;
  const join = Array.from({ length: 3 }, () => automatedMessage("fixture", "notice", "長".repeat(HOOK_CONTEXT_CHARS / 3))).join("\n");
  await startNextTurn(engine, join);
  expect(submitted).toHaveLength(1);
  expect((submitted[0]?.length ?? Infinity) <= HOOK_CONTEXT_CHARS).toBe(true);
  expect(submitted[0]).toContain("元の処理の記録");
});
