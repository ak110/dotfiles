import { reportMisdetectionGuidance, reportNotices } from "./automated_message.ts";

export const toolDescription = "作業の途中で、ユーザーにそのまま読んでもらう内容を送る。作業の実況や最後の回答には使わない。最後の回答は通常のテキストで届く。";
export const recoveryRoute = "自動終了など送信後にツールを呼ぶ完了報告は kind: completion で送る。長い報告の前は `send_to_user_preflight({})` で前提を確認する。拒否後は通知の `body_ref` だけで保存本文を渡し、修正が必要な場合だけ本文の該当箇所を編集する。";

export const questionRoute = "回答を求める質問・選択は、ツール一覧に`AskUserQuestion`があればそれで尋ね、なければmessageで送る。";
// `AWI化ステータス`の値ごとに、理由の先頭に置く区分名と、区分名で始まらない場合の警告を対応付ける。
// 書式と区分の定義元は`skills/report-to-user/SKILL.md`「進捗報告」にある。警告は区分を本文に挙げ、定義元を読まずに直せるようにする。
// `済`の着手状態と根拠、`修正`の意味判定は担当が行い、この書式検査では判定しない。
// 判定は区分名と冒頭の語句との文字列照合だけとし、理由の意味は推定しない。送達は止めない。
function statusCheck<const Value extends "不要" | "予定", const Category extends string>(
  value: Value,
  categories: readonly Category[],
  form: string,
) {
  return { value, categories, warning: reportNotices.status({ value, categories, form }) };
}

const STATUS_CHECKS = [
  statusCheck(
    "不要",
    ["非欠陥", "処置済み", "被覆", "所有範囲外", "見送り"],
    "<理由>",
  ),
  statusCheck("予定", ["判断待ち", "認可待ち", "入力待ち", "書込競合"], "<再開条件>"),
] as const;
// `不要`の理由（区分名の後）の冒頭が、原因を調べていないことを見送りの根拠にしている形。「未調査を理由に見送らない」のように助詞が続く説明は除く。
// 「原因は未確定だが、既存AWIへ引き継ぎ済み」のように逆接が続く形は、後段の処置・担当を理由にしているため除く。
// Stopの直接応答でも同じ判定を行う（`agent_toolkit/_hooks/improvement_status_advisor.py`の`UNINVESTIGATED_REASON`）。判定語を変える場合は両方を合わせる。
const UNINVESTIGATED_REASON = /^(?:原因(?:が|は)?(?:まだ)?(?:未調査|未確定|未特定|不明)|原因を(?:まだ)?(?:調べて|調査して|特定して)いない|未調査(?![をにと]))(?!(?:だ|です)?(?:が|けれど|けど)|ながら|ものの|でも)/;
const UNINVESTIGATED_WARNING = reportNotices.uninvestigated();
const STATUS_MARKER = /AWI化ステータス:\s*(不要|予定)[ \t]*/g;
const DEFERRAL_FIELDS = ["作り込み側の候補", "見逃し側の候補", "比較結論"] as const;
const DEFERRAL_FIELD = /(作り込み側の候補|見逃し側の候補|比較結論)\s*[:：]\s*([^;；\n]*)/g;

// 自動挿入の要素とフェンス内を除いた行。Pythonの`runtime_inserted.report_lines`と同じ境界にし、フェンスの境界はnullで返す。
function unfencedLines(message: string): (string | null)[] {
  const lines: (string | null)[] = [];
  let fence: string | undefined;
  const text = message.replace(/<(atk-auto|agent-toolkit-auto-inserted|agent-toolkit-hook-message)(?:\s[^>]*)?>[\s\S]*?<\/\1>/g, "");
  for (const line of text.split(/\r\n?|\n/)) {
    const marker = /^\s*(`{3,}|~{3,})/.exec(line);
    if (marker) {
      const run = marker[1]!;
      if (fence === undefined) fence = run;
      else if (run[0] === fence[0] && run.length >= fence.length) fence = undefined;
      lines.push(null);
    } else if (fence === undefined) lines.push(line);
  }
  return lines;
}

// 引用と字下げのコード例を除き、項目記号と字下げを外した報告の本文行。
function reportBodyLines(message: string): string[] {
  const lines: string[] = [];
  for (const line of unfencedLines(message)) {
    if (line === null || line.startsWith("\t") || line.trimStart().startsWith(">")) continue;
    if (!/^ {0,3}(?:[-*+]|\d+[.)])[ \t]/.test(line) && line.startsWith("    ")) continue;
    lines.push(line.replace(/^ {0,3}(?:(?:[-*+]|\d+[.)])[ \t]+)?/, "").trimEnd());
  }
  return lines;
}

const LIST_ITEM = /^ {0,3}(?:[-*+]|\p{Decimal_Number}+[.)])[ \t]+/u;
function reportedLines(message: string): string[] {
  const lines: string[] = [];
  let improvementList = false;
  const source = unfencedLines(message);
  for (const [i, line] of source.entries()) {
    if (line === null || /^(?: {4}|\t|\s*>)/.test(line)) {
      improvementList = false;
      continue;
    }
    improvementList = improvementList && LIST_ITEM.test(line);
    const body = line.replace(LIST_ITEM, "").replace(/^ {0,3}/, "").trimEnd();
    if ((body === "気付いた改善点:" || body === "改善案:") && LIST_ITEM.test(source[i + 1] ?? "")) {
      improvementList = true;
    } else if (improvementList || body.startsWith("気付いた改善点:")) {
      lines.push(body);
    }
  }
  return lines;
}

export function reportWarnings(message: string, deliveryId?: string, skipped: readonly string[] = []): string[] {
  const warnings = new Set<string>();
  function warn(check: string, warning: string): void {
    if (skipped.includes(check)) return;
    if (deliveryId === undefined) {
      warnings.add(warning);
      return;
    }
    const guidance = reportMisdetectionGuidance({ check, deliveryId });
    warnings.add(warning.replace('kind="warn">', `kind="warn" check="${check}" delivery_id="${deliveryId}">`)
      .replace("</atk-auto>", `${guidance}\n</atk-auto>`));
  }
  const clockClaims = reportBodyLines(message).map((line) => line.replace(/`[^`\n]+`/g, ""));
  if (clockClaims.some((line) => /(?:^|[^0-9A-Za-z_])(?:(?:[01]?\d|2[0-3]):(?:[0-5][xX]|[xX][0-9xX])|(?:[012][xX]|[xX][0-9xX]):(?:[0-5][0-9xX]|[xX][0-9xX]))(?![0-9A-Za-z_])/.test(line))) {
    warn("clock-claim", reportNotices.maskedTime());
  }
  const items = [...new Set(reportedLines(message))];
  const missingStatus = items.filter((line) => !line.includes("AWI化ステータス:"));
  if (missingStatus.length) warn("status-missing", reportNotices.missingStatus({ lines: missingStatus }));
  for (const line of items) {
    for (const matched of line.matchAll(STATUS_MARKER)) {
      const check = STATUS_CHECKS.find((candidate) => candidate.value === matched[1])!;
      const rest = line.slice((matched.index ?? 0) + matched[0].length);
      const category = check.categories.find((name) => rest.startsWith(name));
      if (category === undefined) warn(check.value === "不要" ? "status-unnecessary-kind" : "status-planned-kind", check.warning);
      const reason = rest.slice(category?.length ?? 0).replace(/^[ \t、,]+/, "");
      if (check.value === "不要" && UNINVESTIGATED_REASON.test(reason)) warn("uninvestigated-reason", UNINVESTIGATED_WARNING);
      if (check.value === "不要" && category === "見送り") {
        const report = rest.split("AWI化ステータス:", 1)[0]!;
        const values = new Map([...report.matchAll(DEFERRAL_FIELD)].map((field) => [field[1], field[2]!.replace(/[\s。）」)]+$/g, "")]));
        const missing = DEFERRAL_FIELDS.filter((name) => !values.get(name));
        if (missing.length > 0) warn("deferral-comparison", reportNotices.incompleteComparison({ missing }));
      }
    }
  }
  return [...warnings];
}
