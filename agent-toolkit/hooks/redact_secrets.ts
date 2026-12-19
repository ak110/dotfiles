import type { EngineInterface, On } from "claude-code";
import { secretNotices } from "./automated_message.ts";
import { pluginLaunchCommand } from "./plugin_launch.ts";

// 伏せる値・正規表現・印・順序は agent_toolkit/_atk/secret_values.py が決め、ここは受け取った一覧を当てるだけにする。  pyfltr: allow-comment
// session.appendの書き換えは保存と送信の前に働くため、モデルも会話の記録も元の値を読まない。  pyfltr: allow-comment
// 設計と、PostToolUseを使わない理由はdocs/development/design-hooks-secret-redaction.mdにある。  pyfltr: allow-comment

type Rule = { marker: string; source: string };
type Catalog = { minimumLength: number; blocks: Rule[]; values: { marker: string; value: string }[]; patterns: Rule[]; problems: string[] };
type Compiled = { values: Catalog["values"]; blocks: [RegExp, string][]; patterns: [RegExp, string][]; minimumLength: number };
type State = { catalog?: Compiled; loadedAt: number; loading?: Promise<void>; notified: Set<string> };

const REFRESH_MS = 60_000;

// Pythonだけが受け付ける正規表現が1つあっても、残りの値は伏せ続ける。  pyfltr: allow-comment
export function compile(catalog: Catalog): Compiled {
  const rules = (items: Rule[]): [RegExp, string][] => items.flatMap(({ marker, source }): [RegExp, string][] => {
    try {
      return [[new RegExp(source, "g"), marker]];
    } catch {
      catalog.problems.push(marker);
      return [];
    }
  });
  return { values: catalog.values, blocks: rules(catalog.blocks), patterns: rules(catalog.patterns), minimumLength: catalog.minimumLength };
}

function redactText(text: string, catalog: Compiled): string {
  for (const [pattern, marker] of catalog.blocks) text = text.replace(pattern, () => marker);
  for (const { marker, value } of catalog.values) text = text.replaceAll(value, () => marker);
  for (const [pattern, marker] of catalog.patterns) {
    text = text.replace(pattern, (matched: string) => matched.length >= catalog.minimumLength ? marker : matched);
  }
  return text;
}

// 画像などのbase64（`data`）は文字として読まれないため、そのまま渡す。  pyfltr: allow-comment
export function redactTree<T>(value: T, catalog: Compiled): T {
  if (typeof value === "string") return redactText(value, catalog) as T;
  if (Array.isArray(value)) return value.map((item) => redactTree(item, catalog)) as T;
  if (typeof value !== "object" || value === null) return value;
  return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, key === "data" ? item : redactTree(item, catalog)])) as T;
}

async function load($: EngineInterface, state: State): Promise<void> {
  const failed = (cause: string) => (state.catalog ? secretNotices.stale : secretNotices.unavailable)({ cause });
  let notice = "";
  try {
    const command = pluginLaunchCommand($.plugin.root, "skills/atk-mode/scripts/secret_catalog.py");
    const result = await $.process.run(command, { timeoutMs: 30_000 });
    if (result.exitCode !== 0) {
      notice = failed(`一覧を作るコマンドが終了コード${result.exitCode}で終わった`);
    } else if (result.isStdoutTruncated) {
      notice = failed("一覧が長く、途中で切れた");
    } else {
      const catalog = JSON.parse(result.stdout) as Catalog;
      state.catalog = compile(catalog);
      if (catalog.problems.length) notice = secretNotices.partial({ cause: catalog.problems.join("、") });
    }
  } catch (error) {
    // 例外の文には、読めなかった一覧の断片が入り得るため、種類だけを示す。  pyfltr: allow-comment
    notice = failed(error instanceof Error ? error.name : "不明な失敗");
  }
  state.loadedAt = await $.clock.now();
  if (notice && !state.notified.has(notice)) {
    state.notified.add(notice);
    $.ui.toast(notice);
  }
}

export function register(on: On): void {
  const state: State = { loadedAt: Number.NEGATIVE_INFINITY, notified: new Set() };
  on("session.append", { door: "tool-result" }, async ($, e, next) => {
    if (await $.clock.now() - state.loadedAt >= REFRESH_MS) {
      state.loading ??= load($, state).finally(() => { state.loading = undefined; });
      await state.loading;
    }
    if (!state.catalog) return next(e);
    const content = redactTree(e.message.content, state.catalog);
    if (JSON.stringify(content) === JSON.stringify(e.message.content)) return next(e);
    return next({ ...e, message: { ...e.message, content } });
  });
}
