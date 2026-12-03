import { expect, mock, test } from "claude-code/testing";

for (const kind of ["restart", "runtime change"] as const) {
  for (const receipt of ["accepted", "dropped", "rejected", "response-lost"] as const) {
    test(`反映操作と自動続行を重ねない: ${kind} ${receipt}`, async ($, on) => {
      mock.env(on, { HOME: "/home/tester" });
      const clock = mock.clock(on);
      const sessionId = "lane04-delivery-probe";
      const file = `/restart-${sessionId}.txt`;
      let record = JSON.stringify({
        phase: "pending",
        waits: [{ id: "test-old-wait", command: "atk agents wait" }],
      });
      const source = kind === "restart" ? "runtime-restart" : "runtime-changes";
      let attempts = 0;
      const notices: string[] = [];
      const warnings: string[] = [];
      on("ui.log", (_$, e) => { warnings.push(e.text); return { value: undefined }; });
      on("session.start", (_$, e) => ({ cwd: e.cwd }));
      on("session.id", () => ({ value: sessionId }));
      on("session.usage", () => ({ value: { startedAt: 0, context: { tokens: 1000, window: 1_000_000, percent: 1 }, rateLimits: [] } }));
      on("command.register", (_$, e) => ({ value: { command: e.name } }));
      on("fs.read", (_$, e) => ({
        value: e.path.endsWith(file) && kind === "restart" ? record : "consumed",
      }));
      on("fs.write", (_$, e) => {
        if (e.path.endsWith(file)) record = e.text;
        return { value: undefined };
      });
      on("prompt.submit", (_$, e) => {
        if (e.text.includes(`source="${source}"`)) {
          attempts++;
          if (attempts === 1 && receipt === "dropped") return { drop: "試験用: promptを受理しなかった" };
          if (attempts === 1 && receipt === "rejected") throw new Error("試験用: promptを受理しない");
          notices.push(e.text);
          if (attempts === 1 && receipt === "response-lost") throw new Error("試験用: prompt受理後の応答欠落");
        }
        return { text: "" };
      });
      const start = () => $.session.start({ cwd: "/work", surface: null, isInteractive: true });
      let commands = 0;
      if (kind === "runtime change") {
        on("fs.list", () => ({ value: [] }));
        on("fs.exists", () => ({ value: false }));
        on("turn.abort", () => ({ value: undefined }));
        on("turn.step", { turnId: /./ }, async function* (_$, e) {
          return { turnId: e.turnId, index: e.index, answer: "", toolUses: [], stopReason: null, usage: null };
        });
        on("turn.complete", () => ({ text: "" }));
        on("turn.start", (_$, e) => ({ turnId: e.turnId }));
        on("command.run", (_$, e) => {
          expect(e.command).toBe("mcp");
          commands++;
          return { text: "test-restored-result" };
        });
      }
      await start();
      if (kind === "runtime change") {
        await $.turn.start({ turnId: "loop", text: "巡回" });
        const result = await $.tool.call({
          tool: "mcp__agent-toolkit__reconnect_mcp", server: "agents_server", tool_use_id: "probe-input",
        });
        expect(JSON.stringify(result)).toContain("applyBy");
        const step = { turnId: "loop", index: 1, model: "haiku", messageCount: 2 };
        for await (const _chunk of $.turn.step(step)) {}
        await $.turn.complete({ turnId: "loop", isAborted: true, reason: "aborted", answer: "", durationMs: 0 });
      }
      await clock.advance(0);
      await start();
      await clock.advance(0);
      expect(attempts).toBe(receipt === "dropped" ? 2 : 1);
      if (kind === "runtime change") expect(commands).toBe(1);
      expect(notices.length).toBe(receipt === "rejected" ? 0 : 1);
      if (receipt !== "rejected") {
        expect(notices[0]).toContain(kind === "restart" ? "test-old-wait" : "test-restored-result");
      }
      if (receipt === "accepted" || receipt === "dropped") {
        expect(warnings).toEqual([]);
      } else {
        expect(warnings.length).toBe(1);
        expect(warnings[0]).toContain("受理したか確認できない");
        if (kind === "restart") {
          expect(warnings[0]).toContain(file);
          expect(JSON.parse(record).waits).toEqual([{ id: "test-old-wait", command: "atk agents wait" }]);
        } else {
          expect(warnings[0]).toContain("test-restored-result");
        }
      }
    });
  }
}
