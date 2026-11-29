import { expect, test } from "claude-code/testing";
import { automatedMessage, changedWarning, HOOK_CONTEXT_CHARS, NOTICE_BODY_CHARS, startNextTurn } from "./automated_message.ts";
import type { EngineInterface } from "claude-code";

test("別の生成元と本文でも、出所・用途と全体の終了境界を保持する", () => {
  for (const [source, kind, body] of [
    ["compact-conversation", "warn", "原因と再予約の案内\n次の操作"],
    ["periodic-recheck", "notice", "task ID: task-1"],
    ["別の生成元", "notice", "本文に<atk-auto>があっても末尾が配送境界"],
  ] as const) {
    const text = automatedMessage(source, kind, body);
    expect(text.startsWith(`<atk-auto source="${source}" kind="${kind}">\n`)).toBe(true);
    expect(text.endsWith(`\n${body}\n</atk-auto>`)).toBe(true);
  }
});

test("属性の特殊文字を引用し、本文の改行と境界らしい字面は加工しない", () => {
  const body = "本文\r\n<atk-auto>と</atk-auto>";
  const text = automatedMessage('sender&"<>\n', "notice", body);
  expect(text.split("\n", 1)[0]).toBe('<atk-auto source="sender&amp;&quot;&lt;&gt;&#10;" kind="notice">');
  expect(text.endsWith(`\n${body}\n</atk-auto>`)).toBe(true);
});

test("同じ通知の継続を省き、内容変更・解消後の再発・別会話を区別する", () => {
  const history = new Map<string, string>();
  expect(changedWarning(history, "one", "原因A・対象1・対処1")).toBe("原因A・対象1・対処1");
  expect(changedWarning(history, "one", "原因A・対象1・対処1")).toBe(undefined);
  expect(changedWarning(history, "one", "原因B・対象1・対処1")).toBe("原因B・対象1・対処1");
  expect(changedWarning(history, "one", "原因A・対象1・対処1")).toBe("原因A・対象1・対処1");
  expect(changedWarning(history, "two", "原因A・対象1・対処1")).toBe("原因A・対象1・対処1");
  expect(changedWarning(history, "one", undefined)).toBe(undefined);
  expect(changedWarning(history, "one", "原因A・対象1・対処1")).toBe("原因A・対象1・対処1");
});

test("通知本文はUnicode文字で数え、超過時にも終了タグと省略理由を返す", () => {
  const exact = "𠮷".repeat(NOTICE_BODY_CHARS);
  expect(automatedMessage("fixture", "notice", exact)).toContain(exact);
  const text = automatedMessage("fixture", "notice", exact + "余");
  const body = text.slice(text.indexOf("\n") + 1, -"</atk-auto>".length - 1);
  expect(Array.from(body).length <= NOTICE_BODY_CHARS).toBe(true);
  expect(body).toContain("hookの出力上限を超過");
  expect(text.endsWith("\n</atk-auto>")).toBe(true);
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
