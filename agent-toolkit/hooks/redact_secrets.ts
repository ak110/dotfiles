import type { EngineInterface, On, SessionAppendInput } from "claude-code";
import { secretNotices } from "./automated_message.ts";
import { pluginLaunchCommand } from "./plugin_launch.ts";

// 伏せる値・正規表現・印・順序は agent_toolkit/_atk/secret_values.py が決め、ここは受け取った一覧を当てるだけにする。
// session.appendの書き換えは保存と送信の前に働くため、モデルもセッション記録も元の値を読まない。
// 設計と、PostToolUseを使わない理由はdocs/development/design-hooks.md「秘匿値の置き換え」にある。
// pyfltr: allow-comment(判断の理由)

type Rule = { marker: string; source: string };
type Catalog = { minimumLength: number; blocks: Rule[]; values: { marker: string; value: string }[]; patterns: Rule[]; problems: string[] };
type Compiled = { values: Catalog["values"]; blocks: [RegExp, string][]; patterns: [RegExp, string][]; minimumLength: number };
type Notice = { key: string; text: string };
type State = {
  catalog?: Compiled; general?: Compiled; loadedAt: number; loading?: Promise<void>; notice?: Notice; notified: Set<string>;
};
type Content = SessionAppendInput["message"]["content"];

const REFRESH_MS = 60_000;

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

export function redactTree<T>(value: T, catalog: Compiled): T {
  if (typeof value === "string") return redactText(value, catalog) as T;
  if (Array.isArray(value)) return value.map((item) => redactTree(item, catalog)) as T;
  if (typeof value !== "object" || value === null) return value;
  return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, key === "data" ? item : redactTree(item, catalog)])) as T;
}

async function loadGeneral($: EngineInterface): Promise<Compiled | undefined> {
  try {
    const rules = JSON.parse(await $.fs.read(`${$.plugin.root}/hooks/secret_patterns.json`)) as Pick<Catalog, "minimumLength" | "blocks" | "patterns">;
    return compile({ ...rules, values: [], problems: [] });
  } catch {
    return undefined;
  }
}

async function load($: EngineInterface, state: State): Promise<void> {
  let cause = "";
  state.notice = undefined;
  try {
    const command = pluginLaunchCommand($.plugin.root, "skills/atk-mode/scripts/secret_catalog.py");
    const result = await $.process.run(command, { timeoutMs: 30_000 });
    if (result.exitCode !== 0) {
      cause = `一覧を作るコマンドが終了コード${result.exitCode}で終わった`;
    } else if (result.isStdoutTruncated) {
      cause = "一覧が長く、途中で切れた";
    } else {
      const catalog = JSON.parse(result.stdout) as Catalog;
      state.catalog = compile(catalog);
      if (catalog.problems.length) {
        const text = secretNotices.partial({ cause: catalog.problems.join("、") });
        state.notice = { key: text, text };
      }
    }
  } catch (error) {
    // 例外の文には、読めなかった一覧の断片が入り得るため、種類だけを示す。 pyfltr: allow-comment(判断の理由)
    cause = error instanceof Error ? error.name : "不明な失敗";
  }
  if (cause && state.catalog) {
    state.notice = { key: "stale", text: secretNotices.stale({ cause }) };
  } else if (cause) {
    state.general ??= await loadGeneral($);
    state.notice = { key: "unavailable", text: secretNotices.unavailable({ cause, general: state.general !== undefined }) };
  }
  state.loadedAt = await $.clock.now();
}

async function takeNotice($: EngineInterface, state: State, agentId: string | undefined): Promise<string | undefined> {
  const { notice, notified } = state;
  if (!notice) return undefined;
  // `/clear`の後の会話とほかの担当の会話は、前に届いた知らせを読めない。 pyfltr: allow-comment(判断の理由)
  const session = `${await $.session.id()}\n${notice.key}`;
  if (!notified.has(session)) $.ui.toast(notice.text);
  notified.add(session);
  const key = `${agentId ?? "main"}\n${session}`;
  if (notified.has(key)) return undefined;
  notified.add(key);
  return notice.text;
}

function withNotice(content: Content, notice: string): Content {
  const index = content.findIndex((block) => block.type === "tool_result");
  if (index < 0) return [...content, { type: "text", text: notice }];
  return content.map((block, position) => {
    if (position !== index || block.type !== "tool_result") return block;
    const body = block.content;
    return { ...block, content: Array.isArray(body) ? [...body, { type: "text", text: notice }] : [body, notice].filter(Boolean).join("\n") };
  });
}

export function register(on: On): void {
  const state: State = { loadedAt: Number.NEGATIVE_INFINITY, notified: new Set() };
  on("session.append", { door: "tool-result" }, async ($, e, next) => {
    if (!state.catalog || await $.clock.now() - state.loadedAt >= REFRESH_MS) {
      state.loading ??= load($, state).finally(() => { state.loading = undefined; });
      await state.loading;
    }
    const rules = state.catalog ?? state.general;
    const redacted = rules ? redactTree(e.message.content, rules) : e.message.content;
    const notice = await takeNotice($, state, e.agentId);
    const content = notice ? withNotice(redacted, notice) : redacted;
    if (JSON.stringify(content) === JSON.stringify(e.message.content)) return next(e);
    return next({ ...e, message: { ...e.message, content } });
  });
}
