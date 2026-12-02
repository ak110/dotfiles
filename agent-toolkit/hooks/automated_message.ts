import type { EngineInterface } from "claude-code";

export const NOTICE_BODY_CHARS = 3_000;
export const HOOK_CONTEXT_CHARS = 6_000;
const OVER_LIMIT = "hookの出力上限を超過。";

export function fitsNotice(body: string): boolean {
  return body.length <= NOTICE_BODY_CHARS || Array.from(body).length <= NOTICE_BODY_CHARS;
}

function attribute(value: string): string {
  return value.replaceAll("&", "&amp;").replaceAll('"', "&quot;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll("\r", "&#13;").replaceAll("\n", "&#10;").replaceAll("\t", "&#9;");
}

export function automatedMessage(source: string, kind: string, body: string): string {
  let text = body;
  if (!fitsNotice(body)) {
    const suffix = `\n${OVER_LIMIT}長い通知の末尾を省略した。`;
    text = Array.from(body).slice(0, NOTICE_BODY_CHARS - suffix.length).join("").trimEnd() + suffix;
  }
  const message = `<atk-auto source="${attribute(source)}" kind="${attribute(kind)}">\n${text}\n</atk-auto>`;
  return message.length <= HOOK_CONTEXT_CHARS || Array.from(message).length <= HOOK_CONTEXT_CHARS
    ? message
    : `<atk-auto source="hook" kind="notice">\n${OVER_LIMIT}通知の配送標識が長すぎる。\n</atk-auto>`;
}

// 本文を次のターンの入力として会話へ投入する。Claude Codeはpluginのpromptを会話がidleになってから実行するため、
// 実行中のターンには届かず、ターンの終了後にこの本文だけで新しいターンが始まる。
// 実行中のターンへ届ける本文は、hookのリクエストへの応答（`ui_requests.tsx`の`reason`）に載せ、hookがツール結果へ添える。
export async function startNextTurn($: EngineInterface, text: string): Promise<void> {
  const bounded = text.length <= HOOK_CONTEXT_CHARS || Array.from(text).length <= HOOK_CONTEXT_CHARS
    ? text
    : automatedMessage("hook", "notice", OVER_LIMIT + "次のターンへの入力が長すぎる。元の処理の記録を確認してください。");
  await $.prompt.submit({ text: bounded });
}

// 同じ会話で続く同一通知だけを省き、解消・内容変更・別会話の最初の通知を届ける。
export function changedWarning(history: Map<string, string>, sessionId: string, note: string | undefined): string | undefined {
  if (note === undefined) {
    history.delete(sessionId);
    return undefined;
  }
  if (history.get(sessionId) === note) return undefined;
  history.set(sessionId, note);
  return note;
}
