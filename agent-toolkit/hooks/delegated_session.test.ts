import { expect, test } from "claude-code/testing";
import type { On } from "claude-code";
import { register } from "./register.ts";

test("MCPのtoolイベントにはフックを登録しない", () => {
  const events: string[] = [];
  const callMatchers: unknown[] = [];
  const capture = ((name: string, matcher: unknown) => {
    events.push(name);
    if (name === "tool.call") callMatchers.push(matcher);
    return { catch: () => undefined };
  }) as unknown as On;
  register(capture, {});
  expect(callMatchers).toEqual([{ tool: "mcp__agent-toolkit__reconnect_mcp" }]);
  expect(events.includes("tool.check")).toBe(false);
  expect(events.includes("session.compact")).toBe(true);
});
