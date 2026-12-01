import {BASE_PATH, formatDisplayTime} from "./common.js";

const resetSettings = new Set(["usage_reset_permissions", "codex_auto_reset", "claude_auto_reset"]);

const SETTING_NAMES = {
  execute_model: "実装のモデル", review_model: "レビューのモデル", review_fast_model: "一括置換後レビューのモデル",
  chores_model: "補助作業のモデル", chores_fast_model: "軽量な補助作業のモデル",
  orchestrate_model: "process-loop以外の統括とrun-skillのモデル", cli_model: "process-loop統括CLIのモデル", write_model: "文書執筆のモデル",
  codex_fast_mode: "Codexの高速モード",
  codex_credits_provider: "Codexの有限クレジットの接続先", codex_payg_provider: "Codexの従量課金の接続先",
  claude_payg_weekly_budget_usd: "Claudeの従量課金APIの週次予算上限（USD）",
  codex_payg_weekly_budget_usd: "Codexの従量課金APIの週次予算上限（USD）",
  claude_worker_quota_guard: "Claude週次枠ひっ迫時の新規委譲保護",
  claude_code_mode: "対話Claude CodeのCode Mode",
  claude_usage_limit_wait: "Claudeの利用枠の待機条件", codex_usage_limit_wait: "Codexの利用枠の待機条件",
  session_review_auto_start: "会話の振り返りを自動で開始", weekly_research_x_api: "調査で有償のX APIを使用",
  dotfiles_mode: "dotfilesの配布範囲", agents_concurrency: "委譲先の同時実行数",
  serve_port: "待受ポート", serve_host: "待受アドレス", remote_hosts: "接続先ホスト",
  serve_web_push: "ブラウザーを閉じている間の通知", serve_web_push_details: "通知に含める作業情報",
  serve_plans_root: "計画の保存先", repositories: "リポジトリの登録",
};

function displayName(names, key) {
  return Object.hasOwn(names, key) ? names[key] : key;
}

export function settingName(key) {
  return key;
}

const FAST_MODE_LABELS = {auto: "自動判定", true: "高速", false: "通常"};
const BOOLEAN_LABELS = {true: "有効", false: "無効"};

function choiceLabels(key, item) {
  if (key === "codex_fast_mode") return FAST_MODE_LABELS;
  return item.choices?.length === 2 && item.choices.includes("true") && item.choices.includes("false") ? BOOLEAN_LABELS : {};
}

function valueLabel(key, item, value) {
  if (!value) return "未指定";
  if (item.array) return JSON.parse(value).join("、") || "なし";
  return displayName(choiceLabels(key, item), value);
}

function reflection(key, item, data) {
  const {source} = item;
  if (source === "一時指定" || source?.startsWith("AGENT_TOOLKIT_CONFIG_")) return "上書きの解除後";
  if (data.listen?.[key] && data.listen[key][1] !== "atk config") return "起動時の指定を外して再起動した後";
  if (key === "remote_hosts") return "設定は保存後、計画・セッションは次回起動時";
  if (key.startsWith("serve_")) return "次回のatk serve起動時";
  if (key === "dotfiles_mode") return "次のdotfiles更新時";
  return null;
}

export function savedSettingMessage(payload, before, after) {
  const {key} = payload;
  const old = before?.settings[key];
  const item = after.settings[key];
  if (!old || !item) return "設定を保存しました。";
  const from = valueLabel(key, old, old.saved);
  const to = valueLabel(key, item, item.saved);
  const change = from === to ? to : `${from} → ${to}`;
  const target = item.shared ? (item.shared_sync ? "共有" : "このホストの共有ファイル") : "このホスト";
  const timing = reflection(key, item, after) ?? "次にこの設定を使うとき";
  return `保存済み（${target}）: ${change}。反映: ${timing}。`;
}

export function createSettingsView({
  content, shared, comparison, hostPicker, navigation, state,
  operate, saveShared, selectHost, filterSettings, updateUnsaved, updateWriteControls, setWriteUnavailable,
  rememberSettingFocus, restoreSettingFocus, editorFields,
}) {
  let fieldCount = 0;
  let actionControl;

  function performAction(control, action) {
    actionControl = control;
    try {
      return action();
    } finally {
      actionControl = undefined;
    }
  }
  const guide = "https://github.com/ak110/dotfiles/blob/master/docs/guide/";

  function element(tag, text = "", className = "") {
    const result = document.createElement(tag);
    result.textContent = text;
    if (className) result.className = className;
    return result;
  }

  function section(parent, title, url) {
    const target = element("section");
    const header = element("header", "", "settings-section-heading");
    header.append(element("h3", title, "page-heading"));
    if (url) {
      const link = element("a", "?", "settings-guide");
      link.href = guide + url;
      link.setAttribute("aria-label", `${title}のガイド`);
      link.title = `${title}のガイド`;
      header.append(link);
    }
    target.append(header);
    parent.append(target);
    return target;
  }

  function button(text, action) {
    const result = element("button", text);
    result.type = "button";
    result.addEventListener("click", () => performAction(result, action));
    return result;
  }

  const categoryPicker = document.getElementById("settings-group-picker");
  const categoryLinks = document.getElementById("settings-group-links");

  const compactCategories = matchMedia("(max-width: 48rem)");
  compactCategories.addEventListener("change", () => updateCategories());
  let categoryOptions = [];
  let currentCategory = "";
  function updateCategories() {
    categoryPicker.replaceChildren(...(compactCategories.matches ? categoryOptions : []));
    categoryPicker.value = currentCategory;
  }
  categoryPicker.addEventListener("change", () => chooseGroup(categoryPicker.value));

  function chooseGroup(id) {
    state.activeGroup = id;
    showGroup();
    content.closest("main").scrollTop = 0;
  }

  function sharedScope(syncs) {
    return syncs
      ? "保存先: private-notesのatk-config.json。Git同期により同じprivate-notesを使う全ホストで共有されます。"
      : "保存先: このホストのprivate-notes。同期先が未設定のため、他のホストには反映されません。";
  }

  function field(parent, label, value = "", choices, type = "text", labels = {}) {
    const wrapper = element("div");
    wrapper.className = "settings-field";
    const input = element(choices ? "select" : type === "multiline" ? "textarea" : "input");
    for (const choice of choices ?? []) input.append(new Option(labels[choice] ?? choice, choice));
    if (!choices && type !== "multiline") input.type = type;
    if (type === "multiline") input.rows = 3;
    input.id = `settings-field-${++fieldCount}`;
    const caption = element("label", label);
    caption.htmlFor = input.id;
    input.value = value;
    input.dataset.initialValue = input.value;
    wrapper.append(caption, input);
    parent.append(wrapper);
    return input;
  }

  function settingResult() {
    const output = element("p");
    output.dataset.settingsResult = "";
    output.setAttribute("role", "status");
    return output;
  }

  function form(parent, perform) {
    const result = element("form");
    result.addEventListener("submit", event => {
      event.preventDefault();
      performAction(event.submitter, perform);
    });
    parent.append(result);
    return result;
  }

  function submit(form, label) {
    const control = element("button", label, "button-primary");
    control.type = "submit";
    const actions = element("div", "", "form-actions");
    actions.append(control);
    form.append(actions);
    return control;
  }

  function keyEditor(parent, key, item, data, save = operate) {
    const listen = data.listen ?? {};
    const block = element("details", "", "settings-row");
    const title = settingName(key);
    block.dataset.setting = key;
    block.dataset.search = `${title} ${key} ${item.description ?? ""}`.toLowerCase();
    block.dataset.editor = `setting:${key}`;
    block.dataset.editorLabel = title;
    const summary = element("summary");
    const overview = element("span", "", "settings-row-overview");
    const name = element("span", "", "settings-row-label");
    name.append(element("strong", title));
    const help = element("span", item.description || SETTING_NAMES[key], "secondary-text setting-description");
    help.id = `settings-description-${++fieldCount}`;
    name.append(help);
    summary.setAttribute("aria-describedby", help.id);
    const unsaved = element("span", "未保存", "settings-draft-state secondary-text");
    unsaved.hidden = true;
    name.append(unsaved);
    const readOnly = item.read_only;
    if (item.invalid_local) name.append(element("span", "設定値に問題あり", "secondary-text"));
    else if (readOnly) name.append(element("span", "読み取り専用", "secondary-text"));
    const current = element("span", "", "settings-current-values");
    const labels = choiceLabels(key, item);
    const running = listen[key];
    const differs = item.saved !== item.effective;
    const hasDistinctRunningValue = running && String(running[0]) !== item.effective;
    function appendPreview(label, value, showLabel) {
      const line = element("span", "", "settings-value-line");
      line.append(element("span", label, showLabel ? "secondary-text" : "visually-hidden"),
        element("span", valueLabel(key, item, value)));
      current.append(line);
    }
    if (hasDistinctRunningValue) {
      appendPreview("実行中: ", String(running[0]), true);
      const nextLabel = running[1] === "atk config" ? "次回起動: " : "起動時の指定を外すと: ";
      appendPreview(nextLabel, item.effective, true);
    } else {
      appendPreview("実効値: ", item.effective, differs);
    }
    if (differs) appendPreview("保存済み: ", item.saved, true);
    overview.append(name, current);
    summary.append(overview);
    block.append(summary);
    const description = element("div", "", "settings-setting-info");
    const details = element("div", "", "settings-setting-details secondary-text");
    if (title !== key) details.append(element("code", key, "setting-key"));
    if (item.source) details.append(element("p", `設定値のソース: ${item.source}`));
    if (running) details.append(element("p", `実行中の値のソース: ${running[1]}`));
    if (item.format) details.append(element("p", `形式: ${item.format}`));
    if (item.default !== undefined) details.append(element("p", `初期値: ${item.default || "未指定"}`));
    if (item.shared) details.append(element("p", sharedScope(item.shared_sync)));
    if (item.invalid_local) {
      description.append(element("p", "この端末のconfig.jsonに無効な値があります。共有値を変更する前に、端末の設定ファイルを修正してください。", "notice notice-warning"));
      description.append(details);
      block.append(description);
      parent.append(block);
      return block;
    }
    if (readOnly) {
      description.append(details);
      block.append(description);
      parent.append(block);
      return block;
    }
    const controls = element("div", "", "settings-setting-controls");
    block.append(controls);
    const output = settingResult();
    if (item.array) {
      const list = element("ul");
      for (const value of JSON.parse(item.saved)) {
        const row = element("li", value + " ");
        row.append(button(`${value}を削除`, () => save({action: "array-remove", key, value}, output)));
        list.append(row);
      }
      controls.append(list);
      const editor = form(controls, () => save({action: "array-add", key, value: input.value}, output));
      const input = field(editor, "追加するホスト");
      input.required = true;
      submit(editor, "追加");
    } else if (key !== "repositories") {
      const editor = form(controls, () => save({action: "set", key, value: input.value}, output));
      editor.classList.add("settings-scalar-form");
      const input = field(editor, "保存値", item.saved, item.choices,
        item.environment || (!item.choices && item.saved?.length > (key.endsWith("_model") ? 30 : 48)) ? "multiline" : "text", labels);
      if (key === "serve_port") input.inputMode = "numeric";
      output.id = `${input.id}-result`;
      input.setAttribute("aria-describedby", `${help.id} ${output.id}`);
      submit(editor, "保存");
    }
    controls.append(output);
    if (item.error) controls.append(element("p", item.error, "notice notice-warning"));
    if (item.environment) {
      controls.append(element("p", `保存先: ${item.storage}。${item.shared_sync ? "Git同期で全ホストに共有する。" : "Gitの同期先がないため他ホストへは未反映。"}秘密値の[REDACTED]は保持、値の入力で上書き、行の削除で変数を削除する。`, "secondary-text"));
      controls.append(element("p", item.import_status, "secondary-text"));
    }
    const timing = reflection(key, item, data);
    if (timing) controls.append(element("p", `反映: ${timing}`, "secondary-text settings-reflection"));
    controls.append(details);
    parent.append(block);
    return block;
  }

  function repositoryEditor(parent, repo = "", attributes = {}) {
    const box = element("details");
    box.dataset.editor = `repository:${repo}`;
    box.append(element("summary", repo || "リポジトリを追加"));
    const identifier = repo ? null : field(box, "リポジトリID・URL・ローカルパス");
    const edit = field(box, "編集可否", attributes.edit ?? "deny", ["allow", "awi", "deny"]);
    const path = field(box, "ワークツリー", attributes.path);
    const loop = field(box, "process-loopの対象", String(attributes.process_loop ?? false), ["true", "false"]);
    const platforms = field(box, "検証OS（カンマ区切り）", (attributes.platforms ?? ["linux", "windows"]).join(","));
    const branches = field(box, "系統（カンマ区切り）", (attributes.branches ?? []).join(","));
    const defaultBranch = field(box, "省略時の系統", attributes.default_branch);
    const mergeFrom = field(box, "リリース前に取り込む系統（対象=取込元、カンマ区切り）",
      Object.entries(attributes.merge_from ?? {}).map(([target, source]) => `${target}=${source}`).join(","));
    const output = settingResult();
    box.append(button(repo ? "属性を保存" : "追加", () => {
      const data = {action: "repo", operation: repo ? "set" : "add", repo: repo || identifier.value};
      if (!repo || edit.value !== attributes.edit) data.edit = edit.value;
      if (loop.value !== String(attributes.process_loop ?? false)) data.process_loop = loop.value === "true";
      if (platforms.value !== (attributes.platforms ?? ["linux", "windows"]).join(",")) data.platforms = platforms.value;
      if (path.value !== (attributes.path ?? "")) data.path = path.value;
      if (branches.value !== (attributes.branches ?? []).join(",")) data.branches = branches.value;
      if (defaultBranch.value !== (attributes.default_branch ?? "") && branches.value) data.default_branch = defaultBranch.value;
      if (mergeFrom.value !== Object.entries(attributes.merge_from ?? {}).map(([target, source]) => `${target}=${source}`).join(",")) {
        data.merge_from = mergeFrom.value;
      }
      void operate(data, output);
    }));
    if (repo) box.append(button("登録を削除", () => {
      if (window.confirm(`${repo}の登録を削除しますか？`)) void operate({action: "repo", operation: "remove", repo}, output);
    }));
    box.append(output);
    parent.append(box);
  }

  function sameSharedSetting(data, key) {
    const here = state.localData?.settings[key];
    const there = data.settings?.[key];
    return Boolean(state.localData?.shared_identity && data.shared_identity === state.localData.shared_identity &&
      here?.shared && there?.shared);
  }

  function groupId(key) {
    return key.startsWith("weekly_") || key === "session_review_auto_start" ? "automation" :
      key.endsWith("_model") ? "models" : key === "codex_fast_mode" || key === "agents_concurrency" ? "model_options" :
      (key.startsWith("serve_") || key === "remote_hosts") ? "serve" :
      key === "repositories" ? "repos" : /usage|reset|quota_guard/.test(key) ? "usage" :
      /payg_weekly_budget|provider|_env(?:_file)?$/.test(key) ? "connections" : "other";
  }

  // 表示順はサーバーが返す定義順（MUTABLE_KEY_DEFAULTSの順）に従い、ここで並べ替えない。  pyfltr: allow-comment
  function orderedSettings(settings) {
    return Object.entries(settings).sort(([left], [right]) =>
      Number(right === "remote_hosts") - Number(left === "remote_hosts"));
  }

  let sharedEditors = new Map();

  function scope(group, name) {
    return content.querySelector(`[data-scope="${name}"][data-group="${group}"]`);
  }

  function addScope(group, id, name, title) {
    const target = element("div", "", "settings-scope");
    target.dataset.scope = name;
    target.dataset.group = id;
    const header = element("div", "", "settings-scope-heading");
    const label = element("p", title, "section-heading");
    const valueColumn = element("span", "設定の値", "settings-value-heading secondary-text");
    valueColumn.setAttribute("aria-hidden", "true");
    header.append(label, valueColumn);
    label.id = `settings-scope-${id}-${name}`;
    target.setAttribute("role", "group");
    target.setAttribute("aria-labelledby", label.id);
    target.append(header);
    group.append(target);
    return target;
  }

  const ENGINE_LABELS = {claude: "Claude", codex: "Codex", agy: "agy", opencode: "OpenCode"};

  function leadingEngine(candidates) {
    const engine = String(candidates ?? "").split(",")[0].trim().split(":")[0];
    return displayName(ENGINE_LABELS, engine) || "未指定";
  }

  // エンジン順はモデル名とeffortを変えず、各工程の候補のうちどのエンジンを先に使うかだけを入れ替える。  pyfltr: allow-comment
  // 候補の全文を並べるとモデルを入れ替える操作に見えるため、工程ごとの先頭エンジンの変化を主に示す。  pyfltr: allow-comment
  function engineOrderEditor(name, values, data, apply, scopeNote) {
    const rows = Object.entries(values).map(([key, saved]) => {
      const current = data.settings[key]?.effective;
      return {key, current, saved, before: leadingEngine(current), after: leadingEngine(saved)};
    });
    const changed = rows.filter(row => row.before !== row.after).length;
    const detail = element("details", "", "settings-engine-order");
    detail.dataset.editor = `engine-order:${name}`;
    const summary = element("summary", `エンジン順 ${name}`);
    summary.append(" ", element("span", changed ? `${changed}工程の先頭が変わる` : "今と同じ", "status-chip"));
    detail.append(summary);
    if (scopeNote) detail.append(element("p", scopeNote));
    detail.append(element("p", "各工程のモデルとeffortは今の設定のまま、ClaudeとCodexのどちらを先に使うかだけを切り替えます。"));
    const table = element("table");
    table.createCaption().textContent = `${name}を適用した時に先に使うエンジン`;
    const headers = table.createTHead().insertRow();
    for (const text of ["工程", "今", "適用後"]) {
      const header = element("th", text);
      header.scope = "col";
      headers.append(header);
    }
    const body = table.createTBody();
    for (const row of rows) {
      const line = body.insertRow();
      line.dataset.engineOrderKey = row.key;
      line.toggleAttribute("data-different", row.before !== row.after);
      const heading = element("th", displayName(SETTING_NAMES, row.key).replace(/のモデル$/u, ""));
      heading.scope = "row";
      line.append(heading);
      line.insertCell().textContent = row.before;
      const after = line.insertCell();
      after.textContent = row.after;
      if (row.before !== row.after) {
        after.className = "settings-different";
        after.append(" ", element("span", "変わる", "status-chip"));
      }
    }
    const scroll = element("div", "", "settings-comparison-scroll");
    scroll.append(table);
    detail.append(scroll);
    const full = element("details");
    full.append(element("summary", "保存する候補の全文"));
    for (const row of rows) full.append(element("p", `${row.key}: ${row.saved}`));
    detail.append(full);
    const output = settingResult();
    const actions = element("div", "", "form-actions");
    actions.append(button("適用", () => apply({action: "engine-order", engine_order: name}, output)));
    detail.append(actions, output);
    return detail;
  }

  function renderShared(savedKey, savedEditorKey) {
    const data = state.localData;
    if (!data || !content.querySelector("[data-scope=\"shared\"]")) return;
    const focus = rememberSettingFocus(document.activeElement);
    const old = sharedEditors;
    sharedEditors = new Map();
    for (const target of content.querySelectorAll("[data-scope=\"shared\"]")) target.replaceChildren(target.firstChild);
    const note = element("p");
    note.dataset.sharedComparison = "";
    for (const [key, item] of orderedSettings(data.settings)) {
      if (!item.shared || resetSettings.has(key)) continue;
      const target = scope(groupId(key), "shared");
      const prior = old.get(key);
      if (prior && !item.invalid_local && key !== savedKey &&
          editorFields(prior).some(field => field.value !== field.dataset.initialValue)) {
        target.append(prior);
        const field = editorFields(prior)[0];
        prior.querySelector(".settings-shared-conflict")?.remove();
        if (field.dataset.initialValue !== item.saved) {
          const conflict = element("p", `共有の保存値が変わりました。最新の保存値: ${item.saved}`);
          conflict.className = "settings-shared-conflict notice notice-warning";
          conflict.setAttribute("role", "alert");
          const resolve = keep => {
            field.dataset.initialValue = item.saved;
            if (!keep) field.value = item.saved;
            conflict.remove();
            updateWriteControls();
            updateUnsaved();
          };
          const preserve = button("入力を残す", () => resolve(true));
          const replace = button("保存値を使う", () => resolve(false));
          preserve.dataset.conflictAction = "";
          replace.dataset.conflictAction = "";
          preserve.dataset.sharedConflictAction = "keep";
          replace.dataset.sharedConflictAction = "replace";
          conflict.append(" ", preserve, " ", replace);
          prior.append(conflict);
        }
        sharedEditors.set(key, prior);
      } else {
        const editor = keyEditor(target, key, item, data, saveShared);
        editor.open = prior?.open ?? false;
        const details = editor.querySelector(".settings-setting-details");
        if (details && prior?.querySelector(".settings-setting-details")?.open) details.open = true;
        sharedEditors.set(key, editor);
      }
    }
    const sharedEngineOrders = scope("models", "shared");
    for (const [name, values] of Object.entries(data.engine_orders ?? {})) {
      if (!Object.keys(values).length || !Object.keys(values).every(key => data.settings[key]?.shared)) continue;
      const detail = engineOrderEditor(name, values, data, saveShared);
      detail.open = detail.dataset.editor === savedEditorKey;
      sharedEngineOrders?.append(detail);
    }
    shared.replaceChildren(note);
    renderSharedComparison();
    if (focus?.shared) restoreSettingFocus(focus);
  }

  function renderSharedComparison() {
    const note = shared.querySelector("[data-shared-comparison]");
    const data = state.localData;
    if (!note || !data) return;
    const hasShared = Object.values(data.settings).some(item => item.shared);
    note.replaceChildren(...(hasShared ? ["共有の保存先: private-notes"] : []));
    for (const [name, peer] of Object.entries(data.comparison ?? {})) {
      const common = Object.keys(data.settings).filter(key => sameSharedSetting(peer, key));
      const failed = peer.state === "error" && state.confirmedComparisonFailures.has(name);
      if (peer.state === "ready" && !hasShared) continue;
      if (!failed && !Object.keys(peer.settings ?? {}).length && ["pending", "error"].includes(peer.state)) continue;
      const different = common.filter(key => data.settings[key].saved !== peer.settings[key].saved);
      const summary = failed ? "取得失敗" :
        peer.state === "legacy" ? "旧バージョンのため自動取得なし" :
        peer.state !== "ready" || common.length === 0 ? "共有先の一致は未確認" :
        different.length ? `共有値に差あり（${different.map(settingName).join("、")}）` :
        "共有値は一致";
      const separator = note.hasChildNodes() ? " · " : "";
      note.append(element("span", `${separator}${name}: ${summary}`));
    }
    for (const old of shared.querySelectorAll("[data-provider-warning]")) old.remove();
    const warnings = [["ローカル", data.provider_warnings ?? []],
      ...Object.entries(data.comparison ?? {}).map(([name, peer]) => [name, peer.provider_warnings ?? []])];
    for (const [name, list] of warnings) {
      for (const warning of list) {
        const line = element("p", `${name}: ${warning.message}`, "notice notice-warning");
        line.dataset.providerWarning = name;
        note.after(line);
      }
    }

  }

  function comparisonValue(key, setting, info) {
    if (!setting) return info.state === "ready" ? "未設定" : "未取得";
    const value = String(setting.saved ?? "");
    if (!value || value === "{}") return "未設定";
    if (value === "[]") return "なし";
    if (key === "codex_fast_mode") return displayName({auto: "自動判定", true: "高速", false: "通常"}, value);
    if (key.endsWith("_connections")) {
      const labels = {subscription: "定額契約", credits: "クレジット", payg: "従量課金"};
      return value.split(",").map(name => displayName(labels, name.trim())).join(" → ");
    }
    if (key.endsWith("_usage_limit_wait")) {
      return displayName({never: "待たない", "five-hour": "5時間枠の回復を待つ", always: "回復を待つ"}, value);
    }
    return displayName({true: "有効", false: "無効"}, value);
  }

  function renderComparison(data) {
    const prior = comparison.querySelector(".settings-comparison-scroll");
    const scrollLeft = prior?.scrollLeft ?? 0;
    const active = document.activeElement;
    const focusedHost = comparison.contains(active) ? active.dataset.comparisonHost : undefined;
    const hosts = [ ["", {state: "ready", ...state.localData}], ...Object.entries(data.comparison ?? state.localData?.comparison ?? {}) ];
    if (hosts.length === 1) {
      comparison.replaceChildren(element("p", "比較できるホストがありません。接続先ホストを追加すると比較できます。"));
      if (active === prior || focusedHost !== undefined) {
        comparison.closest("details")?.querySelector("summary")?.focus({preventScroll: true});
      }
      return;
    }
    const table = element("table");
    table.createCaption().textContent = "ホストごとの保存値";
    const headers = table.createTHead().insertRow();
    const label = element("th", "設定");
    label.scope = "col";
    headers.append(label);
    for (const [name, info] of hosts) {
      const header = element("th", name || "ローカル");
      header.scope = "col";
      if (info.state === "legacy") header.append(element("p", "旧バージョンのため自動取得なし"));
      headers.append(header);
    }
    const body = table.createTBody();
    for (const key of new Set(hosts.flatMap(([, value]) => Object.keys(value.settings ?? {})))) {
      const values = hosts.map(([name, info]) => {
        if (name ? sameSharedSetting(info, key) : info.settings?.[key]?.shared) return null;
        return {setting: info.settings?.[key], info};
      });
      if (values.every(value => !value || !value.setting)) continue;
      const different = new Set(values.filter(value => value?.setting).map(({setting}) => setting.saved)).size > 1;
      const row = body.insertRow();
      row.toggleAttribute("data-different", different);
      const heading = element("th", settingName(key));
      heading.scope = "row";
      if (different) heading.append(" ", element("span", "相違あり", "status-chip"));
      row.append(heading);
      for (const value of values) {
        const cell = row.insertCell();
        const displayed = value ? comparisonValue(key, value.setting, value.info) : "共有設定を使用";
        for (const [part, segment] of displayed.split(/(?<=[,/])/u).entries()) {
          if (part > 0) cell.append(element("wbr"));
          cell.append(segment);
        }
        if (different && value?.setting && value.setting.saved !== values[0]?.setting?.saved) {
          cell.className = "settings-different";
        }
      }
    }
    const actions = element("div", "", "form-actions");
    let restoreFocus;
    for (const [name] of hosts) {
      const open = button(`${name || "ローカル"}の設定を開く`, () => selectHost(name));
      open.dataset.comparisonHost = name;
      if (name === focusedHost) restoreFocus = open;
      actions.append(open);
    }
    const scroll = element("div", "", "settings-comparison-scroll");
    scroll.tabIndex = 0;
    scroll.setAttribute("role", "region");
    scroll.setAttribute("aria-label", "ホストごとの保存値");
    scroll.append(table);
    comparison.replaceChildren(scroll, actions);
    scroll.scrollLeft = scrollLeft;
    if (active === prior) scroll.focus({preventScroll: true});
    else restoreFocus?.focus({preventScroll: true});
  }

  function renderHost(data) {
    const root = document.createDocumentFragment();
    const groups = {
      models: section(root, "工程別モデル", "claude-code-models.md#工程別モデル設定"),
      connections: section(root, "接続・資格情報", "claude-code-connections.md#接続の使い分け"),
      usage: section(root, "利用枠", "claude-code-models.md#利用枠とリセット設定"),
      automation: section(root, "週次・自動実行", "claude-code-settings.md#atk-config"),
      repos: section(root, "リポジトリ", "claude-code-wi.md#処理対象と検証os"),
      serve: section(root, "atk serve", "claude-code-serve.md#atk-serveの画面"),
      other: section(root, "その他の設定とパス", "claude-code-settings.md#atk-config"),
      temporary: section(root, "一時指定", "claude-code-connections.md#緊急時だけ従量課金を許可する"),
    };
    const candidates = element("details");
    candidates.append(element("summary", "モデル候補の例"));
    for (const [engine, models] of Object.entries(data.model_candidates ?? {})) {
      candidates.append(element("p", `${engine}: ${models.join(", ")}`));
    }
    if (data.model_candidates) groups.models.append(candidates);
    for (const warning of data.provider_warnings ?? []) {
      groups.connections.append(element("p", `${state.host || "ローカル"}: ${warning.message}`, "notice notice-warning"));
    }
    const settings = orderedSettings(data.settings).filter(([key]) => !resetSettings.has(key));
    const hostTitle = `このホストだけ（${state.host || "ローカル"}）`;
    const scopes = {};
    const scopeParents = {...groups, model_options: groups.models};
    for (const id of ["models", "model_options", "connections", "usage", "automation", "repos", "serve", "other"]) {
      const suffix = id === "model_options" ? ": 高速モード・同時実行数" : "";
      addScope(scopeParents[id], id, "shared", `全ホスト共通${suffix}`);
      scopes[id] = addScope(scopeParents[id], id, "host", `${hostTitle}${suffix}`);
    }
    for (const [key, item] of settings) {
      if ((!state.host && item.shared) || (state.host && sameSharedSetting(data, key))) continue;
      if (key !== "repositories" || !data.repositories) keyEditor(scopes[groupId(key)], key, item, data);
    }
    for (const [key, value] of orderedSettings(data.paths)) scopes[groupId(key)].append(element("p", `${key}: ${value}`));
    for (const [repo, attributes] of Object.entries(data.repositories ?? {})) {
      if (!attributes.path && /^[^/]+\/[^/]/.test(repo) && !repo.startsWith("/")) {
        const missing = element("p", `${repo}: この端末には未登録。atk config repos set ${repo} --path <clone>`);
        missing.dataset.repositoryUnlinked = repo;
        groups.repos.append(missing);
      }
      repositoryEditor(groups.repos, repo, attributes);
    }
    if (data.repositories) repositoryEditor(groups.repos);
    if (data.model_order_policy) groups.usage.append(element("p", data.model_order_policy));
    const usageLink = element("a", "利用枠の使用率とリセット権を見る");
    usageLink.href = BASE_PATH + "/usage";
    groups.usage.append(usageLink);
    if (data.temporary) renderTemporary(groups.temporary, data);
    else groups.temporary.remove();
    const engineOrders = scopes.models;
    for (const [name, values] of Object.entries(data.engine_orders ?? {})) {
      if (Object.keys(values).some(key => !data.settings[key] || data.settings[key].read_only)) continue;
      if (Object.keys(values).every(key => state.host ? sameSharedSetting(data, key) : data.settings[key].shared)) continue;
      const sharedSetting = Object.keys(values).find(key => data.settings[key].shared);
      const scopeNote = sharedSetting ? sharedScope(data.settings[sharedSetting].shared_sync) : "";
      engineOrders.append(engineOrderEditor(name, values, data, operate, scopeNote));
    }
    content.replaceChildren(root);
    renderShared();
    categoryLinks.replaceChildren();
    for (const [id, group] of Object.entries(groups)) {
      if (!group.parentNode) continue;
      group.id = `settings-group-${id}`;
      const control = button(group.querySelector("h3").textContent, () => chooseGroup(id));
      control.classList.add("choice-button");
      control.dataset.group = id;
      control.setAttribute("aria-controls", group.id);
      categoryLinks.append(control);
    }
    const options = [new Option("ローカル", ""), ...(data.hosts ?? []).map(name => new Option(name, name))];
    hostPicker.replaceChildren(...options);
    hostPicker.value = state.host;
    filterSettings();
    updateWriteControls();
  }

  function showGroup(searching = false) {
    const controls = [...categoryLinks.querySelectorAll("button")];
    const groups = controls.map(control => document.getElementById(control.getAttribute("aria-controls")));
    for (const target of content.querySelectorAll("[data-scope]")) {
      target.hidden = searching ? !target.querySelector("[data-setting]:not([hidden])") : target.children.length === 1;
    }
    const available = groups.map(group => [...group.children].some(child =>
      !child.hidden && !child.matches(".page-heading, .settings-section-heading")));
    const active = controls.some((control, index) => available[index] && control.dataset.group === state.activeGroup) ?
      state.activeGroup : controls[available.indexOf(true)]?.dataset.group;
    for (const [index, control] of controls.entries()) {
      const selected = !searching && available[index] && control.dataset.group === active;
      control.hidden = searching || !available[index];
      groups[index].hidden = searching ? !groups[index].querySelector("[data-setting]:not([hidden])") : !selected;
      if (selected) control.setAttribute("aria-current", "page");
      else control.removeAttribute("aria-current");
    }
    categoryOptions = controls.flatMap((button, index) =>
      available[index] ? [new Option(button.textContent, button.dataset.group)] : []);
    currentCategory = active ?? "";
    updateCategories();
    navigation.hidden = searching || !available.some(Boolean);
  }

  function renderTemporary(temporary, data) {
    temporary.dataset.editor = "temporary";
    temporary.append(element("p", "保存値は変わりません。期限を空欄にすると解除するまで有効です。"));
    const entries = Object.entries(data.temporary.values);
    if (entries.length) {
      const current = element("ul");
      for (const [name, value] of entries) current.append(element("li", `${name}: ${value}`));
      temporary.append(current);
      if (data.temporary.until) temporary.append(element("p", `有効期限: ${formatDisplayTime(data.temporary.until)}`));
    }
    const keys = Object.keys(data.settings).filter(key => data.settings[key].temporary && !data.settings[key].read_only);
    if (!keys.length) return;
    const output = settingResult();
    const editor = form(temporary, () => {
      void operate({action: "temporary", key: key.value, value: value.value,
        until: until.value ? new Date(until.value).toISOString() : null}, output);
    });
    const key = field(editor, "キー", keys[0], keys);
    function valueField(parent) {
      const setting = data.settings[key.value];
      return field(parent, "値", setting.effective, setting.choices, "text", choiceLabels(key.value, setting));
    }
    let value = valueField(editor);
    key.addEventListener("change", () => {
      const replacement = document.createDocumentFragment();
      const next = valueField(replacement);
      value.parentElement.replaceWith(replacement);
      value = next;
    });
    const until = field(editor, "期限（このブラウザーの時刻）", "", null, "datetime-local");
    submit(editor, "一時指定を保存");
    if (entries.length) temporary.append(button("一時指定を全解除", () => operate({action: "temporary-clear"}, output)));
    temporary.append(output);
  }

  return {button, element, renderComparison, renderHost, renderShared, renderSharedComparison, showGroup,
    getActionControl: () => actionControl};
}
