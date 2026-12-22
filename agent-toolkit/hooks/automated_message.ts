import type { EngineInterface, PromptSubmitResult } from "claude-code";
import type { RuntimeChange } from "./state.d.ts";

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

// 可変長の診断や一覧は末尾に置く。上限で省略しても次の操作を残すため。 pyfltr: allow-comment
export const languageNotices = {
  unavailable: ({ diagnostic }: { diagnostic: string }) =>
    automatedMessage("response-language", "warn",
      "記述言語を判定できず、元の操作を続けた。\n次の操作: 二重実行を防ぐため元の操作は再発行せず、診断を保全して検査スクリプトの配置と終了状態を調べてください。" +
      "不具合なら agent-basics:bugfix で認可内の配布物・設定を修復し、不要な再操作を避けるため言語検査だけを確かめてください（正常なら修復は不要）。" +
      "回復結果か、回復できない分の影響・試した手段・再開の条件を伝えてください。" +
      `\n診断: ${diagnostic}。`),
  englishInput: () => automatedMessage("response-language", "block",
    "送信する入力本文を英語主体と判定し、表示を止めた。" +
    "地の文が日本語主体でも、冒頭が`Now`・`Next`・`Then`などの英語の語で始まる本文は同じ判定になる。" +
    "内容と引用・入力素材を保ち、説明を日本語で書き直して同じ呼び出しを再発行してください。"),
};

const COMPACT_RETRY = "圧縮が必要ならcompact_conversationを引数なしで再予約してください。";
export const compactionRequestNotices = {
  requiresTerminal: "圧縮後の自動再開は、対話画面がある時だけ予約できます。圧縮だけが必要なら`compact_conversation`を引数なしで再実行してください。",
  reserved: "圧縮を予約しました。完了ではないため、現在のターンを終え、ホストから圧縮結果が届くのを待ってください。",
};

export function uiRequestCleanupNotice({ error }: { error: string }): string {
  const characters = Array.from(error);
  const diagnostic = characters.length > 400 ? characters.slice(0, 400).join("") + "（残りは省略）" : error;
  return "セッション内の一時要求を回収できませんでした。通常の要求処理は続行します。保存先の権限と診断を確認してください。" +
    `\n診断: ${diagnostic}`;
}

const secretRetry = "\n次の操作: 1分後に自動で作り直す。続く時は`atk config get protected_env_names`の診断を確かめ、セッションを開始し直してください。";

export const secretNotices = {
  unavailable: ({ cause }: { cause: string }) => automatedMessage("redact-secrets", "warn",
    `APIキーなどを伏せる仕組みが、このセッションで働いていない。ツールの結果は元のままセッションに入る。原因: ${cause}${secretRetry}`),
  stale: ({ cause }: { cause: string }) => automatedMessage("redact-secrets", "warn",
    `APIキーなどを伏せる一覧を更新できなかった。前に作れた一覧で伏せ続けるが、その後に足した値は伏せられない。原因: ${cause}${secretRetry}`),
  partial: ({ cause }: { cause: string }) => automatedMessage("redact-secrets", "warn",
    `APIキーなどを伏せる一覧の一部を作れなかった。読めた分だけを伏せる。読めない設定: ${cause}` +
    "\n次の操作: 設定のキーは`atk serve`の「設定」→「接続・資格情報」で書き直し、ファイルは読み取りの権限を確かめてください。"),
};

export const compactionNotices = {
  noTerminal: () => automatedMessage("compact-conversation", "warn",
    "対話画面が無いため圧縮と自動再開を取り消した。圧縮だけが必要ならcompact_conversationを引数なしで再予約してください。"),
  failed: ({ cause }: { cause: string }) => automatedMessage("compact-conversation", "warn",
    "セッションの圧縮の予約実行に失敗した。予約状態は解除済み。通常の作業を続けてください。" + COMPACT_RETRY + `原因: ${cause}`),
  resumeFailed: ({ cause }: { cause: string }) => automatedMessage("compact-conversation", "warn",
    `セッションの圧縮は完了したが、自動再開に失敗した。作業を続ける時は次の入力で再開を指示してください。原因: ${cause}`),
  resumed: () => automatedMessage("compact-conversation", "notice",
    "セッションの圧縮が完了した。作業契約と圧縮前の記録から残る工程を復元し、作業を続けてください。"),
  // 直後の復元通知が読み取り先を示すため、ここでは再掲しない。 pyfltr: allow-comment
  restoreContext: () => automatedMessage("compact-conversation", "notice",
    "セッションが圧縮され、圧縮前のやり取りと要約は現在のコンテキストにない。" +
    "直後の復元通知が示す作業契約とセッションの要約を読み、作業状態を復元してください。" +
    "同じ通知が示すスキルと手順書も、作業を再開する前に読み直してください。"),
};

const handoffRecovery = "正式後任として引き継いだ子の通知・終了結果は、agent-toolkit:delegate/references/continuation.md「後任の起動と子の回収」に従ってください。";
type RuntimeResults = { results: RuntimeChange["results"]; unanswered: string[] };

function runtimeChangeBody(results: RuntimeResults): string {
  const guidance = "反映操作の結果。応答本文から成功・失敗を区別し、未確認の対象は状態を確認してから再実行してください。保持した作業と子の結果回収を続けてください。";
  const full = guidance + "\n" + JSON.stringify(results).replaceAll("<", "\\u003c");
  if (fitsNotice(full)) return full;
  const summary = {
    failed: results.results.filter(({ error }) => error !== undefined).map(({ target }) => target),
    unverified: [...results.unanswered, ...results.results.filter(({ error }) => error === undefined).map(({ target }) => target)],
  };
  return guidance + "\n長い診断を省略した。未反映のまま進む害を防ぐため、診断を表示していない対象は成功とみなさず状態を確認してください。\n" +
    JSON.stringify(summary).replaceAll("<", "\\u003c");
}

export const runtimeNotices = {
  changeUncertain: (results: RuntimeResults) => "反映結果を次のターンが受理したか確認できない。反映操作を繰り返す前に、次の記録で対象の状態を確認してください。" + handoffRecovery + "\n" + runtimeChangeBody(results),
  restartUncertain: (recordPath: string) => "再起動後の続行要求を受理したか確認できない。再実行する前に、セッションと再開記録で続行済みか確認してください。" + handoffRecovery + "\n再開記録: " + JSON.stringify(recordPath),
  restartRecordNotUpdated: (recordPath: string) => "\n再開記録を更新できなかった。再実行する前に現在の記録を確認してください: " + JSON.stringify(recordPath),
  changed: ({ results }: { results: RuntimeResults }) => automatedMessage("runtime-changes", "notice", runtimeChangeBody(results)),
  restarted: ({ waits, recordPath }: { waits: readonly { id: string; command: string }[]; recordPath: string }) => {
    const guidance = "再起動後のセッションを再開した。保持した作業記録と委譲先の状態を確認し、引数なしのatk agents waitを背景で発行し直して結果を回収してください。" +
      "未完了の工程から続けてください。";
    const full = guidance + "\n停止済み待機の識別: " + JSON.stringify(waits).replaceAll("<", "\\u003c");
    return automatedMessage("runtime-restart", "notice", fitsNotice(full) ? full : guidance +
      "\n停止済み待機の一覧は表示上限を超えた。再開記録を読み、waitsの全IDを確認してください。\n再開記録: " +
      JSON.stringify(recordPath).replaceAll("<", "\\u003c"));
  },
  resumed: ({ root, source, cause }: { root: string; source: string; cause: string }) => automatedMessage(source, "notice",
    `${cause}による中断後、このターンを自動的に開始した。` +
    `${JSON.stringify(`${root}/skills/report-to-user/references/usage-limit.md`)}を読み、その手順に沿って再開情報を取得し、` +
    "最初の未完了工程から続けてください。未完了の作業が無い場合、既に続行済みの場合、" +
    "ユーザーが中止を指示している場合は、何もせず終えてください。"),
};

export function sendRouteNotice({ tool, listed }: { tool: string; listed: boolean }): string {
  return automatedMessage(listed ? "send-to-user-contract" : "send-to-user-search", "notice",
    "ツール呼び出しが続く本文は `send_to_user`。質問と承認は本文で聞かず `AskUserQuestion`。最後の回答は通常のテキスト。送達後は新しい結果とユーザーに頼む操作。" +
    (listed ? `REPL: \`await tools['${tool}']({message})\`（文字列を返す）。` : `検索対象: \`${tool}\`。`) +
    "長い報告前は `send_to_user_preflight`。検索は `searchTools`。");
}

export function permissionRequestNotice({ requestId, display }: { requestId: string; display: string }): string {
  const instructions = "要求JSON全体を質問本文に逐語で含め、AskUserQuestionでユーザーへ確認してください。" +
    "無認可実行と情報欠落を防ぐため、allow_choiceの選択肢と拒否の選択肢を提示して回答を代筆せず実回答を待ち、" +
    "コード全体・実入力・出所・scopeを省略しないでください。";
  const inline = instructions + "\n" + display;
  const readRequest = JSON.stringify({ action: "get", request_id: requestId });
  const reference = `要求全文は通知の上限を超えた。agents_serverのpermissionsで ${readRequest} を取得し、保留中の要求と既存UWIの回答原文・出所を確認してください。未確認の承認を防ぐため、全文を取得できない場合は確認を進めないでください。\n` + instructions;
  return automatedMessage("permissions-panel", "notice", fitsNotice(inline) ? inline : reference);
}

export const reportNotices = {
  missingStatus: ({ lines }: { lines: readonly string[] }) => {
    const targets = lines.join(" / ").replaceAll("<", "&lt;");
    const shown = targets.length > 1200 ? targets.slice(0, 1200) + "…" : targets;
    return automatedMessage("send-to-user", "warn",
      `次の改善点に\`AWI化ステータス:\`がない: ${shown}\n` +
      "次の操作: 採らない案は報告に載せず、各項目の行頭に`気付いた改善点:`を置き、同じ行の`AWI化ステータス:`に" +
      "`済 <WI名>`・`予定 <区分>`・`修正`・`不要 <区分>`のどれかを付けてください。" +
      "根拠: `agent-toolkit:report-to-user/SKILL.md`「完了報告前の次の一手と改善点の回収」「進捗報告」。");
  },
  status: ({ value, categories, form }: { value: "不要" | "予定"; categories: readonly string[]; form: string }) => {
    const listed = categories.map((name) => `\`${name}\``).join("・");
    const detail = value === "不要"
      ? "`見送り`の理由には`作り込み側の候補:`・`見逃し側の候補:`・`比較結論:`をセミコロンで区切って書いてください。"
      : "";
    return automatedMessage("send-to-user", "warn",
      `本文は表示済みである。\`AWI化ステータス: ${value}\`の直後に区分名が無い行がある。` +
      `以後の該当行は\`AWI化ステータス: ${value} <区分> ${form}\`とし、区分は${listed}から選んでください。${detail}`);
  },
  uninvestigated: () => automatedMessage("send-to-user", "warn",
    "`AWI化ステータス: 不要`の理由が、原因を調べていないことを見送りの根拠にしている箇所がある。本文は表示済みである。" +
    "担当と処置を決めるために必要な範囲を調べ、該当する理由を調査・処置の結果に基づいて更新してください。"),
  maskedTime: () => automatedMessage("send-to-user", "warn",
    "本文は表示済みである。時刻の一部が伏せ字になっている。観測値か、推定と分かる時間帯を示してください。"),
  incompleteComparison: ({ missing }: { missing: readonly string[] }) => automatedMessage("send-to-user", "warn",
    `見送り報告の比較項目が空または欠落している: ${missing.join("、")}。` +
    "同じ報告行に`作り込み側の候補:`・`見逃し側の候補:`・`比較結論:`を、セミコロンで区切って記録してください。"),
};

export function reportMisdetectionGuidance({ check, deliveryId }: { check: string; deliveryId: string }): string {
  const claim = JSON.stringify([{ check, reason: "誤検出と判断した理由", delivery_id: deliveryId }]);
  return `次の操作: 誤検出なら表示済みの本文は再掲せず、次のsend_to_userに \`misdetection=${claim}\` を付けてください。` +
    "同じ送達に誤検出が複数あれば、それぞれの判定名と送達IDの組を1つのmisdetection配列にまとめてください。" +
    '次が質問だけなら、質問の前に `message: "…"` とその申告を付けたsend_to_userを1回呼んでください。';
}

// 本文を次のターンの入力として会話へ投入する。Claude Codeはpluginのpromptを会話がidleになってから実行するため、
// 実行中のターンには届かず、ターンの終了後にこの本文だけで新しいターンが始まる。
// 実行中のターンへ届ける本文は、hookのリクエストへの応答（`ui_requests.tsx`の`reason`）に載せ、hookがツール結果へ添える。
function submitNextTurn($: EngineInterface, text: string): Promise<PromptSubmitResult> {
  const bounded = text.length <= HOOK_CONTEXT_CHARS || Array.from(text).length <= HOOK_CONTEXT_CHARS
    ? text
    : automatedMessage("hook", "notice", OVER_LIMIT + "次のターンへの入力が長すぎる。元の処理の記録を確認してください。");
  return $.prompt.submit({ text: bounded });
}

export async function startNextTurn($: EngineInterface, text: string): Promise<void> {
  await submitNextTurn($, text);
}

export async function deliverRecordedTurn(
  $: EngineInterface,
  text: string,
  begin: () => Promise<boolean>,
  release: () => Promise<void>,
  acknowledge: () => Promise<void>,
  reportUncertain: () => void | Promise<void>,
): Promise<void> {
  if (!(await begin())) return;
  let result: PromptSubmitResult;
  try {
    result = await submitNextTurn($, text);
  } catch {
    // prompt.submitの例外は未受理の証拠にはならない。 pyfltr: allow-comment
    await reportUncertain();
    return;
  }
  if (result.drop !== undefined) {
    await release();
    throw new Error(result.drop);
  }
  try {
    await acknowledge();
  } catch {
    await reportUncertain();
  }
}

export type WarningReservation = {
  deliver(send: (text: string) => unknown): Promise<boolean>;
};

type WarningState = { text: string; phase: "reserved" | "sending" | "delivered" };

export class WarningDelivery {
  private history = new Map<string, WarningState>();

  // pyfltr: allow-comment 未点検は引き続き未点検であり、解消を示すnullの時だけ既往を破棄する。
  reserve(sessionId: string, text: string | null | undefined): WarningReservation | undefined {
    if (text === null) this.history.delete(sessionId);
    if (text == null || this.history.get(sessionId)?.text === text) return undefined;
    const entry: WarningState = { text, phase: "reserved" };
    this.history.set(sessionId, entry);
    return {
      deliver: async (send) => {
        if (this.history.get(sessionId) !== entry || entry.phase !== "reserved") return false;
        entry.phase = "sending";
        try {
          await send(text);
        } catch (error) {
          if (this.history.get(sessionId) === entry) this.history.delete(sessionId);
          throw error;
        }
        entry.phase = "delivered";
        return true;
      },
    };
  }
}
