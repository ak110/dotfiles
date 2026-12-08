import {BOOLEAN_LABELS, choiceLabels, formatDisplayTime, SERVE_HOST, valueLabel} from "./common.js";

// SSH先ホストに残っている廃止済みのリセット設定も編集欄に出さない。codex_auto_resetはアカウント別の設定として除く。 pyfltr: allow-comment
const resetSettings = new Set(["usage_reset_permissions", "account_settings"]);
const usageBudgetSettings = new Set(["claude_payg_weekly_budget_usd", "codex_payg_weekly_budget_usd"]);
const REPOSITORY_SHARED = [
  ["edit", "編集可否", ["allow", "awi", "deny"]],
  ["platforms", "検証OS（カンマ区切り）"],
  ["branches", "系統（カンマ区切り）"],
  ["default_branch", "省略時の系統"],
  ["merge_from", "リリース前に取り込む系統（対象=取込元、カンマ区切り）"],
  ["short_name", "ワークアイテム画面の短縮名"],
];
const GROUPS = [
  ["models", "工程別モデル", "claude-code-models.md#工程別モデル設定"],
  ["connections", "接続・資格情報", "claude-code-connections.md#接続の使い分け"],
  ["usage", "利用枠", "claude-code-models.md#利用枠とリセット設定"],
  ["automation", "週次・自動実行", "claude-code-settings.md#atk-config"],
  ["repos", "リポジトリ", "claude-code-wi.md#処理対象と検証os"],
  ["serve", "atk serve", "claude-code-serve.md#atk-serveの画面"],
  ["other", "環境", "claude-code-settings.md#atk-config"],
  ["temporary", "一時指定", "claude-code-connections.md#緊急時だけ従量課金を許可する"],
];
const GUIDE = "https://github.com/ak110/dotfiles/blob/master/docs/guide/";
const REPOSITORY_HOST_FIELDS = ["ワークツリー", "process-loopの対象"];

export function hostLabel(name) {
  return name || SERVE_HOST;
}

// 一時指定か環境変数が保存値と既定値より優先しているか。  pyfltr: allow-comment
function overridden(item) {
  return item.source === "一時指定" || Boolean(item.source?.startsWith("AGENT_TOOLKIT_CONFIG_"));
}

function reflection(key, item, data) {
  if (overridden(item)) return "上書きの解除後";
  if (data.listen?.[key] && data.listen[key][1] !== "atk config") return "起動時の指定を外して再起動した後";
  if (key === "remote_hosts") return "保存後。計画・セッションは次回起動時";
  if (key.startsWith("serve_")) return "次回のatk serve起動時";
  return null;
}

function groupId(key) {
  return key.startsWith("weekly_") || key === "session_review_auto_start" ? "automation" :
    key.endsWith("_model") ? "models" :
    (key.startsWith("serve_") || key === "remote_hosts") ? "serve" :
    /usage|reset|_payg_account$/.test(key) ? "usage" :
    /provider|_env(?:_file)?$/.test(key) ? "connections" : "other";
}

function element(tag, text = "", className = "") {
  const result = document.createElement(tag);
  result.textContent = text;
  if (className) result.className = className;
  return result;
}

export function button(text, action, className = "") {
  const result = element("button", text, className);
  result.type = "button";
  result.addEventListener("click", action);
  return result;
}

let fieldCount = 0;
function control(choices, multiline, labels = {}) {
  const input = element(choices ? "select" : multiline ? "textarea" : "input");
  for (const choice of choices ?? []) input.append(new Option(labels[choice] ?? choice, choice));
  if (multiline) input.rows = 3;
  input.id = `settings-field-${++fieldCount}`;
  return input;
}

// 既に正しい位置にある要素を付け直すと、入力中のフォーカスが外れる。  pyfltr: allow-comment
function place(parent, node, index) {
  if (parent.children[index] !== node) parent.insertBefore(node, parent.children[index] ?? null);
}

function setValue(input, value) {
  input.value = value;
  input.dataset.initialValue = input.value;
}

function arrayText(saved) {
  try {
    return JSON.parse(saved).join("\n");
  } catch {
    return saved;
  }
}

function joinList(text) {
  return text.split(",").map(part => part.trim()).filter(Boolean).join(",");
}

export function createSettingsHostRow(host, caption) {
  const wrapper = element("div", "", "settings-host-row");
  wrapper.dataset.host = host;
  const label = element("label", caption);
  const value = element("div", "", "settings-host-value");
  wrapper.append(label, value);
  return {wrapper, label, value};
}

function createRow(item, host, rowElement) {
  const row = {
    item, host, inputs: [], pending: null, saved: undefined,
    element: rowElement,
    result: element("p", "", "settings-row-result"),
    note: element("p", "", "settings-row-note secondary-text"),
  };
  row.element.dataset.host = host;
  row.result.dataset.rowResult = "";
  row.result.setAttribute("role", "status");
  row.note.hidden = true;
  return row;
}

export function rowDirty(row) {
  return Boolean(row.pending) || row.inputs.some(input => input.value !== input.dataset.initialValue);
}

export function rowSavable(row) {
  if (!row.inputs.length) return false;
  if (!row.pending) return rowDirty(row);
  if (row.pending.payload.action === "set") return row.payload().value !== row.pending.payload.value;
  return row.inputs.some((input, index) => input.value !== row.pending.values[index]);
}

function changesRepositoryField(row, index) {
  const input = row.inputs[index];
  return input.value !== input.dataset.initialValue ||
    Boolean(row.pending && input.value !== row.pending.values[index]);
}

export function createSettingsView({content, navigation, actions}) {
  const categoryPicker = document.getElementById("settings-group-picker");
  const categoryLinks = document.getElementById("settings-group-links");
  const compactCategories = matchMedia("(width <= 48rem)");
  const sections = new Map();
  const items = new Map();
  const repositories = new Map();
  const temporaries = new Map();
  let activeGroup = "models";
  let state = {names: [""], entries: new Map()};
  let categoryOptions = [];

  compactCategories.addEventListener("change", () => updateCategories());
  categoryPicker.addEventListener("change", () => chooseGroup(categoryPicker.value));

  function updateCategories() {
    categoryPicker.replaceChildren(...(compactCategories.matches ? categoryOptions : []));
    categoryPicker.value = activeGroup;
  }

  function chooseGroup(id) {
    activeGroup = id;
    showGroup();
    content.closest("main").scrollTop = 0;
  }

  function ensureSections() {
    if (sections.size) return;
    for (const [id, title, url] of GROUPS) {
      const target = element("section");
      target.id = `settings-group-${id}`;
      const header = element("header", "", "settings-section-heading");
      target.setAttribute("aria-label", title);
      const link = element("a", "", "settings-guide");
      link.innerHTML = '<svg class="app-icon" aria-hidden="true"><use href="#icon-circle-help"></use></svg>';
      link.href = GUIDE + url;
      link.setAttribute("aria-label", `${title}のガイド`);
      link.title = `${title}のガイド`;
      header.append(link);
      target.append(header);
      content.append(target);
      sections.set(id, target);
      const choice = button(title, () => chooseGroup(id), "choice-button");
      choice.dataset.group = id;
      choice.setAttribute("aria-controls", target.id);
      categoryLinks.append(choice);
    }
  }

  function data(host) {
    return state.entries.get(host)?.data;
  }

  function ready(host) {
    return state.entries.get(host)?.state !== "error" && Boolean(data(host)?.settings);
  }

  function sharedWith(key, host) {
    const local = data("");
    const remote = data(host);
    return Boolean(local?.settings?.[key]?.shared && (!host || (remote?.shared_identity &&
      remote.shared_identity === local.shared_identity && remote.settings?.[key]?.shared)));
  }

  function hostUnavailable(row) {
    const entry = state.entries.get(row.host);
    row.inputs = [];
    const value = row.element.querySelector(".settings-host-value");
    value.replaceChildren();
    if (!entry || entry.state === "loading" && !entry.data) {
      value.append(element("span", "取得中", "inline-loading"));
      return true;
    }
    if (entry.state === "error" && !entry.data?.settings) {
      value.append(element("span", "取得できません", "settings-host-error"));
      return true;
    }
    return false;
  }

  // 保存中・編集中の入力欄は書き換えず、保存済みの値だけを最新にする。  pyfltr: allow-comment
  function reconcileInputs(row, values) {
    const editing = row.saved !== undefined && rowDirty(row);
    const changed = row.saved !== undefined && values.raw !== row.saved;
    row.saved = values.raw;
    row.inputs.forEach((input, index) => {
      if (!editing) setValue(input, values.fields[index]);
      else input.dataset.initialValue = values.fields[index];
    });
    if (editing && changed && !row.pending) {
      row.result.setAttribute("role", "status");
      const latest = values.label ? `（最新: ${values.label}）` : "";
      row.result.textContent = `保存値が変わりました${latest}。保存すると入力した値で上書きします。`;
    }
  }

  function settingRowValues(key, item) {
    const field = item.array ? arrayText(item.saved) : item.saved ?? "";
    return {raw: item.saved, fields: [field], label: valueLabel(key, item, item.saved)};
  }

  function fillSettingRow(row, key) {
    if (hostUnavailable(row)) return;
    const item = data(row.host).settings[key];
    const value = row.element.querySelector(".settings-host-value");
    const notes = [];
    if (!item) {
      value.append(element("span", "このホストのatkにはない設定です", "secondary-text"));
    } else if (item.invalid_local) {
      value.append(element("span", "この端末のconfig.jsonに無効な値があります。端末の設定ファイルを修正してください。", "settings-host-error"));
    } else if (item.read_only) {
      value.append(element("span", valueLabel(key, item, item.effective)));
    } else {
      const multiline = item.environment || item.array || (!item.choices && (item.saved?.length ?? 0) > (key.endsWith("_model") ? 30 : 48));
      const input = control(item.choices, multiline, choiceLabels(key, item));
      if (key === "serve_port") input.inputMode = "numeric";
      row.element.querySelector("label").htmlFor = input.id;
      input.setAttribute("aria-describedby", `${row.item.description.id} ${row.result.id}`);
      value.append(input);
      row.inputs = [input];
      row.saved = undefined;
      reconcileInputs(row, settingRowValues(key, item));
      syncDefaultControl(row, key, item);
      notes.push(...valueNotes(row, key, item));
    }
    showNote(row, notes);
  }

  // 保存値のある行にだけ既定値へ戻す操作を出す。`pinned`を返さない旧版のホストには出さない。  pyfltr: allow-comment
  function syncDefaultControl(row, key, item) {
    const value = row.element.querySelector(".settings-host-value");
    if (!item.pinned) {
      // 押した直後に消えるボタンのフォーカスがBODYへ移らないよう、同じ端末の値の欄へ引き継ぐ。  pyfltr: allow-comment
      const focused = row.clearButton !== undefined && row.clearButton === document.activeElement;
      row.clearButton?.remove();
      row.clearButton = undefined;
      if (focused) row.inputs[0]?.focus();
      return;
    }
    if (!row.clearButton) {
      row.clearButton = button("既定値に戻す", () => {
        void actions.run(row.host, {action: "clear", key, expected: row.saved}, row.result, "保存値を外しました。");
      }, "button-secondary");
      // 名前は表示どおりに保ち、どの端末の行かは端末名のラベルで補う。  pyfltr: allow-comment
      const label = row.element.querySelector("label");
      label.id ||= `settings-host-label-${++fieldCount}`;
      row.clearButton.setAttribute("aria-describedby", label.id);
    }
    if (row.clearButton.parentElement !== value) value.append(row.clearButton);
  }

  function valueNotes(row, key, item) {
    const notes = [];
    // 同じ値でも優先元がある間は既定値の変更に従わないため、「既定値に従う」と出さずに優先元を示す。  pyfltr: allow-comment
    if (item.pinned || (item.pinned === false && !overridden(item))) notes.push(item.pinned ? "固定" : "既定値に従う");
    const running = row.host ? undefined : data("")?.listen?.[key];
    if (running && String(running[0]) !== item.effective) notes.push(`実行中: ${running[0]}（${running[1]}）`);
    if (item.saved !== item.effective || overridden(item)) {
      notes.push(`実効値: ${valueLabel(key, item, item.effective)}（${item.source}）`);
    }
    if (item.error) notes.push(item.error);
    return notes;
  }

  function showNote(row, notes) {
    row.note.textContent = notes.filter(Boolean).join(" ");
    row.note.hidden = !row.note.textContent;
  }

  function refreshRowValues(row, key) {
    const item = data(row.host)?.settings?.[key];
    if (!row.inputs.length || !item || item.read_only || item.invalid_local) {
      fillSettingRow(row, key);
      return;
    }
    reconcileInputs(row, settingRowValues(key, item));
    syncDefaultControl(row, key, item);
    showNote(row, valueNotes(row, key, item));
  }

  function newSettingRow(record, host, label) {
    const {wrapper} = createSettingsHostRow(host, label);
    const row = createRow(record, host, wrapper);
    row.result.id = `settings-row-result-${++fieldCount}`;
    row.element.append(row.result, row.note);
    row.payload = () => {
      const [input] = row.inputs;
      const item = data(host).settings[record.key];
      const value = item.array ? JSON.stringify(input.value.split("\n").map(line => line.trim()).filter(Boolean)) : input.value;
      return {action: "set", key: record.key, value, expected: row.saved};
    };
    row.describe = () => {
      const item = data(host)?.settings?.[record.key];
      if (!item) return "保存しました。";
      // 実効値の状態は行の注記が優先元とともに示すため、操作結果は保存値の事実だけを述べる。  pyfltr: allow-comment
      const following = item.pinned === false ? "（既定値と同じため保存値を外した）" : "";
      return `保存しました: ${valueLabel(record.key, item, item.saved)}${following}。`;
    };
    return row;
  }

  function hostsFor(key) {
    if (!data("")?.settings?.[key]) return [];
    if (!sharedWith(key, "")) return state.names.map(name => [name, hostLabel(name)]);
    const others = state.names.filter(name => name && ready(name) && data(name).settings?.[key] && !sharedWith(key, name));
    return [["", "共通"], ...others.map(name => [name, `${name}（共有外）`])];
  }

  function summaryValue(key) {
    const parts = [];
    for (const [host, label] of hostsFor(key)) {
      if (!data(host)?.settings) continue;
      const item = data(host).settings[key];
      if (!item) continue;
      const running = host ? undefined : data("").listen?.[key];
      let text = valueLabel(key, item, item.effective);
      if (running && String(running[0]) !== item.effective) text = `${running[0]}（次回起動: ${text}）`;
      parts.push([label, text]);
    }
    const distinct = new Set(parts.map(([, text]) => text));
    if (distinct.size <= 1) return parts[0]?.[1] ?? "";
    return parts.map(([label, text]) => `${label}: ${text}`).join(" · ");
  }

  function newRecord(key, title, searchText) {
    const block = element("details", "", "settings-row");
    const summary = element("summary");
    const name = element("strong", title, "settings-row-label");
    const current = element("span", "", "settings-current-values");
    const unsaved = element("span", "", "settings-draft-state");
    unsaved.setAttribute("role", "img");
    unsaved.setAttribute("aria-label", "未保存");
    unsaved.title = "未保存";
    unsaved.hidden = true;
    summary.append(name, current, unsaved);
    const body = element("div", "", "settings-row-body");
    const description = element("p", "", "secondary-text setting-description");
    description.id = `settings-description-${++fieldCount}`;
    summary.setAttribute("aria-describedby", description.id);
    const rows = element("div", "", "settings-host-rows");
    const form = element("form", "", "settings-item-form");
    const outcome = element("p", "", "settings-item-result secondary-text");
    outcome.setAttribute("role", "status");
    const submit = element("button", "保存", "button-primary");
    submit.type = "submit";
    const footer = element("div", "", "form-actions");
    footer.append(outcome, submit);
    form.append(rows, footer);
    body.append(description, form);
    block.append(summary, body);
    const record = {key, block, summary, current, unsaved, description, rows, form, footer, outcome, submit,
      details: element("div", "", "settings-setting-details secondary-text"), hostRows: new Map(), searchText};
    body.insertBefore(record.details, form.nextSibling);
    record.collect = () => [...record.hostRows.values()];
    form.addEventListener("submit", event => {
      event.preventDefault();
      const rows = record.collect();
      // 保存済みの値へ戻した行の古い失敗は、新しい操作の結果と取り違えるため消す。他の行の未解消の失敗は残す。  pyfltr: allow-comment
      for (const row of rows) {
        if (!rowDirty(row) && row.result.getAttribute("role") === "alert") row.result.textContent = "";
      }
      outcome.textContent = rows.some(rowDirty) ? "" : "変更はありません。";
      const savable = rows.filter(rowSavable);
      if (savable.length) actions.save(savable);
    });
    return record;
  }

  function ensureSettingRecord(key, item) {
    let record = items.get(key);
    if (record) return record;
    record = newRecord(key, key, `${key} ${item.description ?? ""}`.toLowerCase());
    record.block.dataset.setting = key;
    record.block.dataset.search = record.searchText;
    record.description.textContent = item.description || "";
    items.set(key, record);
    sections.get(groupId(key)).append(record.block);
    return record;
  }

  function updateDetails(record, key, item) {
    const lines = [];
    if (item.format && !item.choices?.length && key !== "serve_port") lines.push(`形式: ${item.format}`);
    if (item.default !== undefined) lines.push(`既定値: ${item.default || "未指定"}`);
    const timing = reflection(key, item, data(""));
    if (timing) lines.push(`反映: ${timing}`);
    if (item.environment && item.import_status) lines.push(item.import_status);
    const nodes = lines.map(line => element("p", line));
    record.details.replaceChildren(...nodes);
  }

  function reconcileSetting(key) {
    const local = data("").settings[key];
    const record = ensureSettingRecord(key, local);
    updateDetails(record, key, local);
    const wanted = hostsFor(key);
    const keep = new Set(wanted.map(([host]) => host));
    for (const [host, row] of record.hostRows) {
      if (!keep.has(host)) {
        row.element.remove();
        record.hostRows.delete(host);
      }
    }
    for (const [index, [host, label]] of wanted.entries()) {
      let row = record.hostRows.get(host);
      if (row && row.element.querySelector("label").textContent !== label) {
        row.element.remove();
        record.hostRows.delete(host);
        row = undefined;
      }
      if (!row) {
        row = newSettingRow(record, host, label);
        record.hostRows.set(host, row);
        fillSettingRow(row, key);
      } else refreshRowValues(row, key);
      place(record.rows, row.element, index);
    }
    record.block.toggleAttribute("data-shared", sharedWith(key, ""));
    record.current.textContent = summaryValue(key);
    const pinned = wanted.some(([host]) => data(host)?.settings?.[key]?.pinned);
    if (pinned && !record.pinnedBadge) {
      record.pinnedBadge = element("span", "固定", "settings-account-badge secondary-text");
      record.current.after(record.pinnedBadge);
    } else if (!pinned) {
      record.pinnedBadge?.remove();
      record.pinnedBadge = undefined;
    }
    record.submit.hidden = ![...record.hostRows.values()].some(row => row.inputs.length);
  }

  function repositoryValues(attributes = {}) {
    return [
      attributes.edit ?? "deny",
      (attributes.platforms ?? ["linux", "windows"]).join(","),
      (attributes.branches ?? []).join(","),
      attributes.default_branch ?? "",
      Object.entries(attributes.merge_from ?? {}).map(([target, source]) => `${target}=${source}`).join(","),
      attributes.short_name ?? "",
    ];
  }

  function repositoryHostValues(attributes) {
    return [attributes?.path ?? "", String(attributes?.process_loop ?? false)];
  }

  function newRepositoryRecord(repo) {
    const record = newRecord(`repository:${repo}`, repo, repo.toLowerCase());
    record.block.dataset.repository = repo;
    record.block.dataset.search = record.searchText;
    record.summary.querySelector(".settings-row-label").title = repo;
    record.description.remove();
    record.summary.removeAttribute("aria-describedby");
    const common = element("fieldset", "", "settings-repository-shared");
    record.sharedLegend = element("legend", "共通");
    record.scopeNote = element("p", "", "secondary-text settings-repository-scope");
    record.scopeNote.hidden = true;
    record.migrationNotes = element("ul", "", "secondary-text settings-repository-migration");
    record.migrationNotes.hidden = true;
    common.append(record.sharedLegend, record.scopeNote, record.migrationNotes);
    const shared = createRow(record, "", element("div", "", "settings-repository-fields"));
    shared.result.id = `settings-row-result-${++fieldCount}`;
    for (const [name, label, choices] of REPOSITORY_SHARED) {
      const wrapper = element("div", "", "settings-field");
      const input = control(choices);
      input.dataset.attribute = name;
      const caption = element("label", label);
      caption.htmlFor = input.id;
      wrapper.append(caption, input);
      shared.element.append(wrapper);
      shared.inputs.push(input);
    }
    common.append(shared.element);
    shared.payload = () => {
      const payload = {action: "repo", operation: "set", repo};
      shared.inputs.forEach((input, index) => {
        if (!changesRepositoryField(shared, index)) return;
        const name = input.dataset.attribute;
        payload[name] = ["platforms", "branches", "merge_from"].includes(name) ? joinList(input.value) : input.value;
      });
      return payload;
    };
    shared.describe = () => "保存しました。";
    const table = element("table", "", "settings-repository-hosts");
    table.createCaption().textContent = "ホストごと";
    const head = table.createTHead().insertRow();
    for (const title of ["ホスト", ...REPOSITORY_HOST_FIELDS]) {
      const cell = element("th", title);
      cell.scope = "col";
      head.append(cell);
    }
    record.hostBody = table.createTBody();
    record.rows.append(common, table);
    record.footer.after(shared.result);
    record.sharedRow = shared;
    const remove = button("登録を削除", () => {
      if (window.confirm(`${repo}の登録を削除しますか？`)) actions.run("", {action: "repo", operation: "remove", repo}, record.outcome);
    });
    record.footer.prepend(remove);
    record.collect = () => [shared, ...record.hostRows.values()];
    return record;
  }

  function newRepositoryHostRow(record, repo, host) {
    const tr = element("tr");
    const row = createRow(record, host, tr);
    row.result.id = `settings-row-result-${++fieldCount}`;
    const name = element("th", hostLabel(host));
    name.scope = "row";
    tr.append(name, element("td"), element("td"));
    row.payload = () => {
      const [path, loop] = row.inputs;
      const payload = {action: "repo", operation: "set", repo};
      if (changesRepositoryField(row, 0)) payload.path = path.value;
      if (changesRepositoryField(row, 1)) payload.process_loop = loop.value === "true";
      return payload;
    };
    row.describe = () => "保存しました。";
    return row;
  }

  function fillRepositoryHostRow(row, repo) {
    const tr = row.element;
    const [, pathCell, loopCell] = tr.cells;
    pathCell.replaceChildren();
    loopCell.replaceChildren();
    row.inputs = [];
    const entry = state.entries.get(row.host);
    if (!entry?.data?.settings) {
      if (!entry || entry.state === "loading") pathCell.append(element("span", "取得中", "inline-loading"));
      else pathCell.append(element("span", "取得できません", "settings-host-error"));
      loopCell.append(row.result, row.note);
      return;
    }
    // pyfltr: allow-comment 狭い幅は列見出しを隠すため、各欄に項目名を出す。読み上げは入力欄のaria-labelが担う。
    const fieldLabel = text => {
      const label = element("span", text, "settings-repository-field-label");
      label.setAttribute("aria-hidden", "true");
      return label;
    };
    const [pathTitle, loopTitle] = REPOSITORY_HOST_FIELDS;
    const path = control();
    path.setAttribute("aria-label", `${hostLabel(row.host)}の${pathTitle}`);
    const loop = control(["true", "false"], false, BOOLEAN_LABELS);
    loop.setAttribute("aria-label", `${hostLabel(row.host)}の${loopTitle}`);
    pathCell.append(fieldLabel(pathTitle), path);
    loopCell.append(fieldLabel(loopTitle), loop, row.result, row.note);
    row.inputs = [path, loop];
    row.saved = undefined;
    const attributes = entry.data.repositories?.[repo];
    reconcileInputs(row, {raw: JSON.stringify(repositoryHostValues(attributes)), fields: repositoryHostValues(attributes), label: ""});
    row.note.textContent = "";
    row.note.hidden = !row.note.textContent;
  }

  function reconcileRepositories() {
    const local = data("")?.repositories;
    const group = sections.get("repos");
    if (!local) return;
    for (const [repo, record] of repositories) {
      if (repo && !Object.hasOwn(local, repo) && !record.sharedRow.pending) {
        record.block.remove();
        repositories.delete(repo);
      }
    }
    for (const [position, [repo, attributes]] of Object.entries(local).entries()) {
      let record = repositories.get(repo);
      if (!record) {
        record = newRepositoryRecord(repo);
        repositories.set(repo, record);
      }
      const values = repositoryValues(attributes);
      reconcileInputs(record.sharedRow, {raw: JSON.stringify(values), fields: values, label: ""});
      for (const [index, host] of state.names.entries()) {
        let row = record.hostRows.get(host);
        const attributesHere = data(host)?.repositories?.[repo];
        if (!row) {
          row = newRepositoryHostRow(record, repo, host);
          record.hostRows.set(host, row);
          fillRepositoryHostRow(row, repo);
        } else if (!row.inputs.length || !ready(host)) fillRepositoryHostRow(row, repo);
        else reconcileInputs(row, {raw: JSON.stringify(repositoryHostValues(attributesHere)),
          fields: repositoryHostValues(attributesHere), label: ""});
        place(record.hostBody, row.element, index);
      }
      for (const [host, row] of record.hostRows) {
        if (!state.names.includes(host)) {
          row.element.remove();
          record.hostRows.delete(host);
        }
      }
      record.current.textContent = `編集可否: ${attributes.edit ?? "deny"}`;
      const scope = data("")?.repository_scopes?.[repo];
      record.sharedLegend.textContent = scope ? "この端末だけの属性" : "共通";
      record.scopeNote.textContent = scope ?? "";
      record.scopeNote.hidden = !scope;
      const notes = (data("")?.migration_notices ?? []).filter(notice => notice.target === repo);
      record.migrationNotes.replaceChildren(...notes.map(notice => element("li", `共有設定へ移した時の調整: ${notice.detail}`)));
      record.migrationNotes.hidden = notes.length === 0;
      place(group, record.block, position + 1);
    }
    place(group, addRepositoryEditor(), repositories.size + 1);
  }

  let addRepository;
  function addRepositoryEditor() {
    if (addRepository) return addRepository;
    addRepository = element("details", "", "settings-row");
    addRepository.dataset.repositoryAdd = "";
    addRepository.append(element("summary", "リポジトリを追加"));
    const form = element("form", "", "settings-add-repository");
    const output = element("p", "", "settings-row-result");
    output.setAttribute("role", "status");
    const fields = {};
    for (const [name, label, choices] of [["repo", "リポジトリID・URL・ファイルパス"], ...REPOSITORY_SHARED, ["path", `ワークツリー（${SERVE_HOST}）`]]) {
      const wrapper = element("div", "", "settings-field");
      const input = control(choices);
      const caption = element("label", label);
      caption.htmlFor = input.id;
      wrapper.append(caption, input);
      form.append(wrapper);
      fields[name] = input;
    }
    fields.repo.required = true;
    setValue(fields.edit, "deny");
    setValue(fields.platforms, "linux,windows");
    const submit = element("button", "追加", "button-primary");
    submit.type = "submit";
    const footer = element("div", "", "form-actions");
    footer.append(submit);
    form.append(footer, output);
    form.addEventListener("submit", event => {
      event.preventDefault();
      const payload = {action: "repo", operation: "add", repo: fields.repo.value, edit: fields.edit.value, platforms: joinList(fields.platforms.value)};
      for (const name of ["branches", "default_branch", "path", "short_name"]) {
        if (fields[name].value) payload[name] = fields[name].value;
      }
      if (fields.merge_from.value) payload.merge_from = joinList(fields.merge_from.value);
      void actions.run("", payload, output).then(saved => {
        if (!saved) return;
        for (const input of Object.values(fields)) input.value = input.dataset.initialValue ?? "";
        addRepository.open = false;
      });
    });
    addRepository.append(form);
    return addRepository;
  }

  function renderTemporary(host) {
    const group = sections.get("temporary");
    let block = temporaries.get(host);
    const hostData = data(host);
    if (!hostData?.temporary || !ready(host)) {
      block?.remove();
      temporaries.delete(host);
      return;
    }
    const signature = JSON.stringify([hostData.temporary, Object.entries(hostData.settings).map(([key, item]) =>
      [key, item.temporary, item.read_only, item.effective])]);
    const active = document.activeElement;
    if (block && (block.dataset.signature === signature || (block.contains(active) && active.matches("input, select, textarea")))) return;
    const replacement = element("details", "", "settings-row");
    replacement.dataset.temporaryHost = host;
    replacement.dataset.signature = signature;
    replacement.open = block?.open ?? false;
    const entries = Object.entries(hostData.temporary.values);
    const summary = element("summary");
    summary.append(element("strong", hostLabel(host), "settings-row-label"),
      element("span", entries.length ? entries.map(([name, value]) => `${name}: ${value}`).join(" · ") : "なし", "settings-current-values"));
    replacement.append(summary);
    const body = element("div", "", "settings-row-body");
    if (hostData.temporary.until) body.append(element("p", `有効期限: ${formatDisplayTime(hostData.temporary.until)}`));
    const keys = Object.keys(hostData.settings).filter(key => hostData.settings[key].temporary && !hostData.settings[key].read_only);
    const output = element("p", "", "settings-row-result");
    output.setAttribute("role", "status");
    if (keys.length) {
      const form = element("form", "", "settings-temporary-form");
      const keyField = control(keys);
      setValue(keyField, keys[0]);
      const keyWrapper = element("div", "", "settings-field");
      const keyLabel = element("label", "キー");
      keyLabel.htmlFor = keyField.id;
      keyWrapper.append(keyLabel, keyField);
      const valueWrapper = element("div", "", "settings-field");
      let valueField;
      const renderValue = () => {
        const setting = hostData.settings[keyField.value];
        valueField = control(setting.choices, false, choiceLabels(keyField.value, setting));
        setValue(valueField, setting.effective);
        const caption = element("label", "値");
        caption.htmlFor = valueField.id;
        valueWrapper.replaceChildren(caption, valueField);
      };
      renderValue();
      keyField.addEventListener("change", renderValue);
      const untilWrapper = element("div", "", "settings-field");
      const until = control();
      until.type = "datetime-local";
      const untilLabel = element("label", "期限（このブラウザーの時刻）");
      untilLabel.htmlFor = until.id;
      untilWrapper.append(untilLabel, until);
      const submit = element("button", "一時指定を保存", "button-primary");
      submit.type = "submit";
      const footer = element("div", "", "form-actions");
      footer.append(submit);
      if (entries.length) footer.prepend(button("一時指定を全解除", () => actions.run(host, {action: "temporary-clear"}, output)));
      form.append(keyWrapper, valueWrapper, untilWrapper, footer);
      form.addEventListener("submit", event => {
        event.preventDefault();
        void actions.run(host, {action: "temporary", key: keyField.value, value: valueField.value,
          until: until.value ? new Date(until.value).toISOString() : null}, output);
      });
      body.append(form);
    }
    body.append(output);
    replacement.append(body);
    if (block) block.replaceWith(replacement);
    else group.append(replacement);
    if (block?.contains(active)) summary.focus({preventScroll: true});
    temporaries.set(host, replacement);
  }

  function normalizeCandidates(candidates) {
    return String(candidates ?? "").split(",").map(part => part.trim()).filter(Boolean).join(",");
  }

  let engineOrderBlock;
  let engineOrderSelect;
  let engineOrderChanges;
  let engineOrderApply;
  let engineOrderTouched = false;

  function engineOrderTable(values, local) {
    const table = element("table");
    table.setAttribute("aria-label", "適用後のエンジン順");
    const headers = table.createTHead().insertRow();
    for (const text of ["モデル設定", "適用後"]) {
      const heading = element("th", text);
      heading.scope = "col";
      headers.append(heading);
    }
    const body = table.createTBody();
    for (const [key, reordered] of Object.entries(values)) {
      const row = body.insertRow();
      row.dataset.engineOrderKey = key;
      const heading = element("th", key);
      heading.scope = "row";
      row.append(heading);
      const cell = row.insertCell();
      const candidates = normalizeCandidates(reordered).split(",").filter(Boolean);
      cell.textContent = candidates.map(model => model.split(":", 1)[0]).join(" → ");
      if (normalizeCandidates(local.settings[key]?.effective) !== normalizeCandidates(reordered)) {
        cell.className = "engine-order-changed";
        cell.append(element("span", "変更あり", "engine-order-mark"));
      }
    }
    if (body.querySelector(".engine-order-changed")) {
      headers.cells[1].textContent = "適用後（未適用）";
      table.setAttribute("aria-label", "適用後のエンジン順（未適用）");
    }
    return table;
  }

  function renderEngineOrders() {
    const local = data("");
    if (!local?.engine_orders || !Object.keys(local.engine_orders).length) return;
    const orders = Object.entries(local.engine_orders).filter(([, values]) =>
      Object.keys(values).every(key => local.settings[key] && !local.settings[key].read_only && !local.settings[key].error));
    if (!engineOrderBlock) {
      engineOrderBlock = element("div", "", "settings-engine-orders");
      const item = element("details", "", "settings-row settings-engine-order");
      item.dataset.engineOrder = "";
      const summary = element("summary");
      summary.append(element("strong", "engine-order", "settings-row-label"));
      const rowBody = element("div", "", "settings-row-body");
      const field = element("div", "", "settings-engine-order-field");
      const label = element("label", "engine-order", "visually-hidden");
      engineOrderSelect = control([""], false, {"": "未選択"});
      label.htmlFor = engineOrderSelect.id;
      engineOrderSelect.addEventListener("change", () => {
        engineOrderTouched = true;
        renderEngineOrders();
      });
      engineOrderChanges = element("div", "", "settings-comparison-scroll");
      const output = element("p", "", "settings-row-result");
      output.setAttribute("role", "status");
      engineOrderApply = button("適用", () => {
        if (engineOrderApply.getAttribute("aria-disabled") === "true") return undefined;
        const name = engineOrderSelect.value;
        return actions.run("", {action: "engine-order", engine_order: name}, output, `${name} を保存しました。`);
      });
      field.append(label, engineOrderSelect, engineOrderApply);
      rowBody.append(field, engineOrderChanges, output);
      item.append(summary, rowBody);
      engineOrderBlock.append(item);
    }
    // engine-orderは*_modelの並びを切り替える設定のため、最後の*_modelの直後に置き、別系統の設定と分ける。 pyfltr: allow-comment
    const models = sections.get("models");
    const lastModel = [...models.querySelectorAll(":scope > [data-setting$='_model']")].at(-1);
    if (lastModel ? lastModel.nextElementSibling !== engineOrderBlock : engineOrderBlock.parentElement !== models) {
      if (lastModel) lastModel.after(engineOrderBlock);
      else models.append(engineOrderBlock);
    }
    const options = ["", ...orders.map(([name]) => name)];
    const active = engineOrderSelect.value;
    if (JSON.stringify([...engineOrderSelect.options].map(option => option.value)) !== JSON.stringify(options)) {
      engineOrderSelect.replaceChildren(...options.map(name => {
        const option = element("option", name || "未選択");
        option.value = name;
        return option;
      }));
    }
    const exact = orders.find(([, values]) => Object.entries(values).every(([key, reordered]) =>
      normalizeCandidates(reordered) === normalizeCandidates(local.settings[key]?.effective)));
    engineOrderSelect.value = engineOrderTouched && options.includes(active) ? active : exact?.[0] ?? "";
    const values = local.engine_orders[engineOrderSelect.value];
    engineOrderChanges.replaceChildren(...(values ? [engineOrderTable(values, local)] : []));
    if (!values || !engineOrderChanges.querySelector(".engine-order-changed")) engineOrderApply.setAttribute("aria-disabled", "true");
    else engineOrderApply.removeAttribute("aria-disabled");
    let candidates = engineOrderBlock.querySelector("[data-model-candidates]");
    if (!candidates) {
      candidates = element("details", "", "settings-row");
      candidates.dataset.modelCandidates = "";
      const summary = element("summary");
      summary.append(element("strong", "ホストごとに取得したモデル候補", "settings-row-label"));
      candidates.append(summary);
      candidates.append(element("div", "", "settings-row-body"));
      engineOrderBlock.append(candidates);
    }
    const groups = [];
    for (const host of state.names) {
      const snapshot = data(host);
      if (!ready(host) || (host && !snapshot?.model_candidate_engines)) continue;
      const models = Object.entries(snapshot?.model_candidates ?? {});
      if (!models.length) continue;
      const group = element("div");
      group.append(element("strong", hostLabel(host)));
      for (const [engine, names] of models) {
        group.append(element("p", `${engine}: ${names.join(", ")}`));
      }
      groups.push(group);
    }
    candidates.hidden = !groups.length;
    candidates.querySelector(".settings-row-body").replaceChildren(...groups);
  }

  function renderWarnings() {
    const group = sections.get("connections");
    for (const old of group.querySelectorAll("[data-provider-warning]")) old.remove();
    const heading = group.querySelector(".settings-section-heading");
    for (const host of [...state.names].reverse()) {
      for (const warning of data(host)?.provider_warnings ?? []) {
        const line = element("p", `${hostLabel(host)}: ${warning.message}`, "notice notice-warning");
        line.dataset.providerWarning = host;
        heading.after(line);
      }
    }
  }

  // 取得できないホストの理由と再取得は、分類ごとに1回だけ見出しの下へ出す。  pyfltr: allow-comment
  function renderHostFailures() {
    const failures = state.names.filter(host => state.entries.get(host)?.state === "error");
    for (const group of sections.values()) {
      let banner = group.querySelector(":scope > [data-host-failures]");
      if (!failures.length) {
        banner?.remove();
        continue;
      }
      if (!banner) {
        banner = element("div", "", "notice notice-warning settings-host-failures");
        banner.dataset.hostFailures = "";
        group.querySelector(".settings-section-heading").after(banner);
      }
      const signature = JSON.stringify(failures.map(host => [host, state.entries.get(host).reason]));
      if (banner.dataset.signature === signature) continue;
      banner.dataset.signature = signature;
      banner.replaceChildren(...failures.map(host => {
        const line = element("p", `${hostLabel(host)}: ${state.entries.get(host).reason} `);
        line.dataset.failedHost = host;
        line.append(button("再取得", () => actions.retryHost(host), "button-text"));
        return line;
      }));
    }
  }

  let pathRecords = new Map();
  function renderPaths() {
    const group = sections.get("other");
    const keys = new Set(state.names.flatMap(host => Object.keys(data(host)?.paths ?? {})));
    for (const key of keys) {
      let block = pathRecords.get(key);
      if (!block) {
        block = element("details", "", "settings-row");
        block.dataset.path = key;
        block.dataset.search = key;
        const summary = element("summary");
        summary.append(element("strong", key, "settings-row-label"), element("span", "", "settings-current-values"));
        block.append(summary, element("div", "", "settings-row-body"));
        pathRecords.set(key, block);
        group.append(block);
      }
      const values = state.names.filter(host => data(host)?.paths?.[key]).map(host => [hostLabel(host), data(host).paths[key]]);
      block.querySelector(".settings-current-values").textContent = new Set(values.map(([, value]) => value)).size <= 1 ?
        values[0]?.[1] ?? "" : values.map(([host, value]) => `${host}: ${value}`).join(" · ");
      block.querySelector(".settings-row-body").replaceChildren(...values.map(([host, value]) => element("p", `${host}: ${value}`)));
    }
  }

  function render(next) {
    state = next;
    ensureSections();
    const local = data("");
    if (!local?.settings) return;
    for (const key of Object.keys(local.settings)) {
      if (local.settings[key].account_setting || resetSettings.has(key) || usageBudgetSettings.has(key) || key === "repositories" ||
          ["progress_report_argv", "progress_report_minutes"].includes(key)) continue;
      reconcileSetting(key);
    }
    renderEngineOrders();
    reconcileRepositories();
    renderWarnings();
    renderHostFailures();
    renderPaths();
    for (const host of state.names) renderTemporary(host);
    for (const [host, block] of temporaries) if (!state.names.includes(host)) {
      block.remove();
      temporaries.delete(host);
    }
    actions.changed();
  }

  function allRows() {
    return [...items.values(), ...repositories.values()].flatMap(record =>
      [record.sharedRow, ...record.hostRows.values()].filter(Boolean));
  }

  function showGroup(searching = false) {
    const controls = [...categoryLinks.querySelectorAll("button")];
    const available = controls.map(control => {
      const group = sections.get(control.dataset.group);
      return [...group.children].some(child => !child.hidden && !child.matches(".settings-section-heading, [data-host-failures]"));
    });
    const active = controls.some((control, index) => available[index] && control.dataset.group === activeGroup) ?
      activeGroup : controls[available.indexOf(true)]?.dataset.group;
    if (active) activeGroup = active;
    for (const [index, control] of controls.entries()) {
      const group = sections.get(control.dataset.group);
      const selected = !searching && available[index] && control.dataset.group === active;
      control.hidden = searching || !available[index];
      group.hidden = searching ? !group.querySelector(".settings-row:not([hidden], [data-search-excluded])") : !selected;
      if (selected) control.setAttribute("aria-current", "page");
      else control.removeAttribute("aria-current");
    }
    categoryOptions = controls.flatMap((control, index) =>
      available[index] ? [new Option(control.textContent, control.dataset.group)] : []);
    updateCategories();
    navigation.hidden = searching || !available.some(Boolean);
  }

  return {
    render, showGroup, allRows,
    records: () => [...items.values(), ...repositories.values()],
    setActiveGroup(id) { activeGroup = id; },
  };
}
