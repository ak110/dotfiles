import { pluginLaunchCommand } from "./plugin_launch.ts";
import type { EngineInterface, On, SessionMessage } from "claude-code";
import { compactionNotices, startNextTurn } from "./automated_message.ts";
import { cancelCompletion, completionPath } from "./session_exit.ts";

// 実ホストのバージョン・入力・結果と再検証はdocs/development/audit-records-compaction.mdの
// 「agent-toolkit/hooks/compact_conversation.ts：会話圧縮の予約：2026年10月9日」に記録する。
// 圧縮の要約を原本の所在へ置き換える方式の観測と再検証は同資料の
// 「agent-toolkit/hooks/compact_conversation.ts：原本参照圧縮：2026年11月2日」にある。
// 2.1.339で要約モデルを呼ばないことと子の要約の観測は同資料の pyfltr: allow-comment
// 「agent-toolkit/hooks/compact_conversation.ts：要約モデルを呼ばない圧縮：2026年12月8日」にある。 pyfltr: allow-comment
// 公開modの結合試験による予約・失敗の観測と再検証は同資料の pyfltr: allow-comment
// 「agent-toolkit/hooks/compact_conversation.ts：会話圧縮の予約：2026年10月23日」にある。 pyfltr: allow-comment

// 未応答の入力を残す方式の観測と再検証は同資料の pyfltr: allow-comment
// 「agent-toolkit/hooks/compact_conversation.ts：未応答の入力を残す圧縮：2026年12月24日」にある。 pyfltr: allow-comment

type CompactState = { pending: boolean; turnRunning: boolean; scheduled: boolean };

// 残した内容だけで再び圧縮の上限に届くのを防ぐ。21日間の自動圧縮168回では、164回がこの範囲に収まった。 pyfltr: allow-comment
const KEPT_CHARS = 100_000;

function withinLimit(rows: readonly SessionMessage[]): boolean {
  const size = (row: SessionMessage) => row.text.length + JSON.stringify(row.toolUses.map((use) => use.input)).length +
    (row.toolResults ?? []).reduce((sum, result) => sum + result.text.length, 0);
  return rows.reduce((sum, row) => sum + size(row), 0) <= KEPT_CHARS;
}

// 最後の応答より後の行を、本体が渡したまま返す。`handle`の付いた行を返すと、 pyfltr: allow-comment
// 実行中に届いた入力とhookの通知（行には現れない添付）も本体が一緒に残すため、本文の形を読み取らない。 pyfltr: allow-comment
function unansweredRows(messages: readonly SessionMessage[]): { rows: readonly SessionMessage[]; omitted: boolean } {
  let from = messages.findLastIndex((row) => row.role === "assistant") + 1;
  const pending = new Set(messages.slice(from).flatMap((row) => (row.toolResults ?? []).map((result) => result.tool_use_id)));
  if (pending.size > 0) {
    // ツールの結果は対応する呼び出しがないと要求が拒否されるため、呼び出しと、同じ応答の前半の行まで含める。 pyfltr: allow-comment
    while (from > 0 && pending.size > 0) messages[--from]?.toolUses.forEach((use) => pending.delete(use.tool_use_id));
    while (from > 0 && messages[from - 1]?.role === "assistant") from--;
  }
  const rows = messages.slice(from).filter((row) => !row.text.startsWith('<atk-auto source="compact-conversation"'));
  if (withinLimit(rows)) return { rows, omitted: false };
  const inputs = rows.filter((row) => row.role === "user" && !row.toolResults?.length);
  return { rows: withinLimit(inputs) ? inputs : [], omitted: true };
}

function schedule($: EngineInterface, state: CompactState): void {
    if (!state.pending || state.turnRunning || state.scheduled) return;
    state.scheduled = true;
    $.clock.after(0, async () => {
      state.scheduled = false;
      if (state.turnRunning || !state.pending) return;
      const resume = (await $.state.get({ plugin: "agent-toolkit", key: "compactRequested" })).value === "resume";
      // 予約を消す前に完了後の自動終了を取り消し、圧縮の直後に会話が終わらないようにする（session_exit.tsは予約中の終了を止める）。pyfltr: allow-comment
      await cancelCompletion($, await completionPath($));
      await $.state.set({ plugin: "agent-toolkit", key: "compactRequested" }, false);
      let compacted = false;
      try {
        if (resume && (await $.session.surfaces()).length === 0) {
          state.pending = false;
          $.ui.toast(compactionNotices.noTerminal());
          return;
        }
        // $.session.compact()は自身の呼び出しとして再入扱いになり要約モデルが動くため、置換hookへ届く/compactを使う。 pyfltr: allow-comment
        // 観測は監査記録の「agent-toolkit/hooks/compact_conversation.ts：要約モデルを呼ばない圧縮：2026年12月8日」にある。 pyfltr: allow-comment
        await $.command.run({ command: "compact" });
        compacted = true;
        state.pending = false;
      } catch (error) {
        state.pending = false;
        $.ui.toast(compactionNotices.failed({ cause: String(error) }));
      }
      if (resume && compacted) {
        try {
          await startNextTurn($, compactionNotices.resumed());
        } catch (error) {
          $.ui.toast(compactionNotices.resumeFailed({ cause: String(error) }));
        }
      }
    });
}

export function register(on: On): void {
  // modはセッションごとに読み込まれる。予約中だけ状態を保持する。
  const state: CompactState = { pending: false, turnRunning: false, scheduled: false };
  on("session.start", { cwd: /^/ }, async ($, e, next) => {
    const result = await next(e);
    state.turnRunning = (await $.state.get({ plugin: "agent-toolkit", key: "turnRunning" })).value ?? false;
    return result;
  });
  on("session.compact", { trigger: /^(manual|auto|plugin|precompute)$/ }, async ($, e, next) => {
    if (e.agentId !== undefined) return e.trigger === "precompute" ? { skip: "子の会話では要約の先行生成を行わない。" } : next(e);
    // 送り先の案内（register.tsのprompt.submit）を、圧縮後の最初の発話へ再び届ける。 pyfltr: allow-comment
    // 組織の既定でsession.compactが省かれる環境では再送されず、送達の欠落はStopの再掲判定が止める。 pyfltr: allow-comment
    await $.state.set({ plugin: "agent-toolkit", key: "sendContractNotified" }, false);
    const sessionId = await $.session.id();
    const resolved = await $.process.run(pluginLaunchCommand($.plugin.root, "skills/atk-mode/scripts/compaction_record.py", [
      "--session-id", sessionId,
    ]), { timeoutMs: 30_000 });
    if (resolved.exitCode !== 0 || resolved.isStdoutTruncated) return next(e);
    const record: unknown = JSON.parse(resolved.stdout);
    const path = typeof record === "object" && record !== null ? (record as { record_path?: unknown }).record_path : undefined;
    if (typeof path !== "string" || !path) return next(e);
    if (e.trigger === "precompute") return { skip: "会話の記録を参照する圧縮では要約の先行生成を行わない。" };
    const { rows, omitted } = unansweredRows(e.messages);
    return {
      messages: [{
        role: "user" as const,
        text: compactionNotices.restoreContext({ kept: rows.length > 0, omitted }),
        toolUses: [],
      }, ...rows],
    };
  }).catch(($, e, next) => next(e));
  on("turn.start", { turnId: /^/ }, async ($, e, next) => {
    if (e.agentId === undefined) {
      state.turnRunning = true;
      await $.state.set({ plugin: "agent-toolkit", key: "turnRunning" }, true);
    }
    return next(e);
  });
  on("turn.complete", { turnId: /^/ }, async ($, e, next) => {
    const result = await next(e);
    if (e.agentId === undefined) {
      state.turnRunning = false;
      await $.state.set({ plugin: "agent-toolkit", key: "turnRunning" }, false);
      if ((await $.state.get({ plugin: "agent-toolkit", key: "compactRequested" })).value) {
        state.pending = true;
      }
      schedule($, state);
    }
    return result;
  });
  on("session.append", { door: /^(delivery|queue)$/ }, async ($, e, next) => {
    if (e.agentId === undefined) {
      for (const block of e.message.content) {
        if (block.type !== "text" || typeof block.text !== "string") continue;
        for (const notice of block.text.matchAll(/<task-notification>[\s\S]*?<\/task-notification>/g)) {
          const id = notice[0].match(/<task-id>([^<]+)<\/task-id>/)?.[1];
          const status = notice[0].match(/<status>([^<]+)<\/status>/)?.[1];
          if (id && status && ["completed", "failed", "killed"].includes(status)) {
            const waits = (await $.state.get({ plugin: "agent-toolkit", key: "backgroundWaits" })).value ?? {};
            delete waits[id];
            await $.state.set({ plugin: "agent-toolkit", key: "backgroundWaits" }, waits);
          }
        }
      }
    }
    return next(e);
  });
}
