import {BASE_PATH, SERVE_HOST, interruptedByShutdown, requireAnswer, setBusy, unansweredText, valueLabel} from "./common.js";
import {writeRequest} from "./write_request.js";
import {forgetDraft} from "./drafts.js";
import {createOverrideSections} from "./settings_overrides.js";
import {
  arrayText, button, control, createRow, createRowSummary, createSettingsHostRow, element, hostLabel, isProtectionSetting, nextFieldId, place,
  restoreRowDraft, rowDirty, rowSavable, setHostCaption, setValue,
} from "./settings_parts.js";
import {confirmPasskeys, createPasskeyCard} from "./settings_passkeys.js";
import {confirmPublisher, createRepositorySection} from "./settings_repositories.js";


// SSH先ホストに残っている廃止済みのリセット設定も編集欄に出さない。codex_auto_resetはアカウント別の設定として除く。 pyfltr: allow-comment
const resetSettings = new Set(["usage_reset_permissions", "account_settings"]);
const GROUPS = [
  ["connections", "接続・資格情報", "claude-code-connections.md#接続の使い分け"],
  ["usage", "利用枠", "claude-code-models.md#利用枠とリセット設定"],
  ["models", "工程別モデル", "claude-code-models.md#工程別モデル"],
  ["automation", "週次・自動実行", "claude-code-settings.md#atk-config"],
  ["repos", "リポジトリ", "claude-code-wi.md#処理対象と検証os"],
  ["serve", "atk serve", "claude-code-serve.md#atk-serveの画面"],
  ["other", "環境", "claude-code-settings.md#atk-config"],
  ["temporary", "一時指定", "claude-code-connections.md#緊急時だけ従量課金を許可する"],
];
const GUIDE = "https://github.com/ak110/dotfiles/blob/master/docs/guide/";


// 一時指定か環境変数が保存値と既定値より優先しているか。  pyfltr: allow-comment
function overridden(item) {
  return ["一時指定", "環境変数"].includes(publicSource(item.source));
}

const sourceLabels = new Map([
  ["一時指定", "一時指定"],
  ["アカウントの設定", "アカウントの設定"],
  ["共有", "共通設定"],
  ["保存値", "端末の設定"],
  ["省略時の値", "既定値"],
]);

function publicSource(source) {
  if (typeof source === "string" && source.startsWith("AGENT_TOOLKIT_CONFIG_")) return "環境変数";
  return sourceLabels.get(source) ?? "不明";
}

function accountOrigin(item) {
  if (item.origin === "account") return "アカウントの設定";
  return item.origin === "default" ? "既定値" : "不明";
}

function accountEffective(item) {
  return ["true", "false"].includes(item.value) ? `${item.value}（${accountOrigin(item)}）` : "不明";
}

function reflection(key, item, data) {
  if (overridden(item)) return "上書きの解除後";
  if (data.listen?.[key] && data.listen[key][1] !== "atk config") return "起動時の指定を外して再起動した後";
  if (key === "remote_hosts") return "保存後。計画・セッションは次回起動時";
  if (key === "serve_auth") return null;
  if (key.startsWith("serve_")) return "次回のatk serve起動時";
  return null;
}

function groupId(key) {
  if (key.endsWith("_models")) return "models";
  return key.startsWith("weekly_") || key === "session_review_auto_start" || key.startsWith("glatasks_") ? "automation" :
    (key.startsWith("serve_") || key === "remote_hosts") ? "serve" :
    /usage|reset|_payg_account$|_payg_weekly_budget_usd$/.test(key) ? "usage" :
    /provider|_env(?:_file)?$|^protected_|^gemini_(credits|payg)_api_key$/.test(key) ? "connections" : "other";
}

export function createSettingsView({content, navigation, actions}) {
  const categoryPicker = document.getElementById("settings-group-picker");
  const categoryLinks = document.getElementById("settings-group-links");
  const compactGuide = document.getElementById("settings-group-guide");
  const compactCategories = matchMedia("(width <= 48rem)");
  const sections = new Map();
  const items = new Map();
  const accounts = new Map();
  const repositories = new Map();
  const temporaries = new Map();
  let activeGroup = "connections";
  let state = {names: [""], entries: new Map()};
  let categoryOptions = [];
  let glatasksCard = null;
  let glatasksBusy = false;

  function setGlatasksMessage(text, kind) {
    if (!glatasksCard) return;
    glatasksCard.message.hidden = !text;
    if (kind) glatasksCard.message.dataset.tone = kind;
    else delete glatasksCard.message.dataset.tone;
    glatasksCard.message.setAttribute("role", kind === "error" ? "alert" : "status");
    glatasksCard.message.textContent = text;
  }

  // pyfltr: allow-comment 押したボタンは無効にせず処理中の印を出し、フォーカスを保つ。ほかのボタンだけを無効にする。
  function setGlatasksBusy(pressed) {
    glatasksBusy = pressed !== null;
    if (!glatasksCard) return;
    const {connectButton, disconnectButton, retryButton, connectDisabled} = glatasksCard;
    for (const control of [connectButton, disconnectButton, retryButton]) {
      setBusy(control, control === pressed);
      control.disabled = glatasksBusy ? control !== pressed : control === connectButton && connectDisabled;
    }
  }

  function ensureGlatasksCard() {
    if (glatasksCard) return;
    const section = sections.get("automation");
    if (!section) return;
    const card = element("details", "", "settings-row ui-disclosure-row");
    card.id = "settings-glatasks-oauth";
    card.dataset.search = "glatasks oauth 連携 認証 トークン glatasks_url glatasks_list_name";
    const {summary, current: summaryValue} = createRowSummary("GLATasks OAuth連携");
    summaryValue.textContent = "確認中…";
    const body = element("div", "", "settings-row-body ui-disclosure-row-body");
    const statusText = element("p", "連携状態を確認中…", "secondary-text");
    statusText.id = "settings-glatasks-status";
    const message = element("p", "", "ui-notice");
    message.id = "settings-glatasks-message";
    message.setAttribute("role", "status");
    message.hidden = true;
    const actionsRow = element("div", "", "form-actions");
    const connectButton = button("GLATasksと連携", async () => {
      if (glatasksBusy) return;
      setGlatasksBusy(connectButton);
      setGlatasksMessage("", "");
      try {
        const response = requireAnswer(await writeRequest(`${BASE_PATH}/api/glatasks/oauth/start`, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({}),
        }));
        const payload = await response.json().catch(() => ({}));
        if (!response.ok || !payload.authorize_url) {
          setGlatasksMessage(payload.error ?? `連携を始められませんでした（HTTP ${response.status}）。もう一度押してください。`, "error");
          setGlatasksBusy(null);
          return;
        }
        window.location.assign(payload.authorize_url);
      } catch {
        setGlatasksMessage(`連携を始められませんでした。${SERVE_HOST}から応答がありません。「atk serve」が動いているか確かめて、もう一度押してください。`, "error");
        setGlatasksBusy(null);
      }
    }, "button-primary");
    connectButton.disabled = true;
    const disconnectButton = button("連携を解除", async () => {
      if (glatasksBusy) return;
      setGlatasksBusy(disconnectButton);
      setGlatasksMessage("", "");
      try {
        const response = requireAnswer(await writeRequest(`${BASE_PATH}/api/glatasks/oauth/disconnect`, {method: "POST"}));
        if (!response.ok) {
          const payload = await response.json().catch(() => ({}));
          setGlatasksMessage(interruptedByShutdown(payload) ? payload.error : `連携を解除できませんでした（HTTP ${response.status}）。連携は残っています。もう一度押してください。`, "error");
        } else {
          setGlatasksMessage("GLATasksとの連携を解除しました。", "success");
        }
      } catch {
        setGlatasksMessage(unansweredText("連携を解除できた", "上に出る今の連携状態を確かめて、残っていればもう一度押してください。"), "error");
      } finally {
        setGlatasksBusy(null);
        void refreshGlatasksStatus();
      }
    }, "button-secondary");
    disconnectButton.hidden = true;
    const retryButton = button("再取得", async () => {
      if (glatasksBusy) return;
      setGlatasksBusy(retryButton);
      await refreshGlatasksStatus();
      setGlatasksBusy(null);
      // pyfltr: allow-comment 隠れたボタンは、次の描画までフォーカスを持ったままに見える。
      if (retryButton.hidden && [document.body, retryButton].includes(document.activeElement)) summary.focus();
    }, "button-secondary");
    retryButton.hidden = true;
    actionsRow.append(connectButton, disconnectButton, retryButton);
    body.append(statusText, message, actionsRow);
    card.append(summary, body);
    section.append(card);
    glatasksCard = {card, summaryValue, statusText, message, connectButton, disconnectButton, retryButton, connectDisabled: true};
  }

  async function refreshGlatasksStatus() {
    if (!glatasksCard) return;
    try {
      const response = await fetch(`${BASE_PATH}/api/glatasks/status`, {cache: "no-store"});
      if (!response.ok) throw new Error();
      const info = await response.json();
      glatasksCard.retryButton.hidden = true;
      if (!info.url) {
        glatasksCard.summaryValue.textContent = "未設定";
        glatasksCard.statusText.textContent = "未設定（glatasks_url を設定して保存してください）";
        glatasksCard.connectDisabled = true;
        glatasksCard.connectButton.textContent = "GLATasksと連携";
        glatasksCard.disconnectButton.hidden = !info.connected;
      } else if (info.connected && info.url_matches) {
        glatasksCard.summaryValue.textContent = "連携済み";
        glatasksCard.statusText.textContent = `連携済み（${info.auth_url}）`;
        glatasksCard.connectDisabled = false;
        glatasksCard.connectButton.textContent = "再連携する";
        glatasksCard.disconnectButton.hidden = false;
      } else if (info.connected) {
        glatasksCard.summaryValue.textContent = "要再連携";
        glatasksCard.statusText.textContent = `別のURL（${info.auth_url}）で連携済みです。現在のURLで再連携してください。`;
        glatasksCard.connectDisabled = false;
        glatasksCard.connectButton.textContent = "GLATasksと連携";
        glatasksCard.disconnectButton.hidden = false;
      } else {
        glatasksCard.summaryValue.textContent = "未連携";
        glatasksCard.statusText.textContent = "未連携";
        glatasksCard.connectDisabled = false;
        glatasksCard.connectButton.textContent = "GLATasksと連携";
        glatasksCard.disconnectButton.hidden = true;
      }
      if (!glatasksBusy) glatasksCard.connectButton.disabled = glatasksCard.connectDisabled;
    } catch {
      glatasksCard.summaryValue.textContent = "取得失敗";
      glatasksCard.statusText.textContent = "連携状態を取得できませんでした。「再取得」を押してください。";
      glatasksCard.retryButton.hidden = false;
    }
  }

  compactCategories.addEventListener("change", () => updateCategories());
  categoryPicker.addEventListener("change", () => chooseGroup(categoryPicker.value));

  function updateCategories() {
    categoryPicker.replaceChildren(...(compactCategories.matches ? categoryOptions : []));
    categoryPicker.value = activeGroup;
  }

  function chooseGroup(id) {
    activeGroup = id;
    showGroup();
    // pyfltr: allow-comment 選んだ分類をURLに残し、再読込と別の画面からの復帰で同じ分類を開く。
    const url = new URL(location.href);
    url.searchParams.set("group", activeGroup);
    history.replaceState(history.state, "", url);
    content.closest("main").scrollTop = 0;
  }

  function ensureSections() {
    if (sections.size) return;
    for (const [id, title, url] of GROUPS) {
      const target = element("section", "", "settings-group ui-panel");
      target.dataset.plain = "";
      target.id = `settings-group-${id}`;
      target.dataset.size = "rows";
      target.dataset.settingsGroup = id;
      const header = element("header", "", "settings-section-heading");
      const heading = element("h3", title, "section-heading ui-panel-title");
      heading.id = `settings-group-${id}-heading`;
      target.setAttribute("aria-labelledby", heading.id);
      const link = element("a", "", "settings-guide ui-corner");
      link.innerHTML = '<svg class="app-icon" aria-hidden="true"><use href="#icon-circle-help"></use></svg>';
      link.href = GUIDE + url;
      link.setAttribute("aria-label", `${title}のガイド`);
      link.title = `${title}のガイド`;
      header.append(heading, link);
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
      showNote(row, []);
      return true;
    }
    if (entry.state === "error" && !entry.data?.settings) {
      value.append(element("span", "取得できません", "settings-host-error"));
      showNote(row, []);
      return true;
    }
    return false;
  }

  // 保存中・編集中の入力欄は書き換えず、保存済みの値だけを最新にする。  pyfltr: allow-comment
  function reconcileInputs(row, values) {
    const first = row.saved === undefined;
    const editing = !first && rowDirty(row);
    let changed = !first && values.raw !== row.saved;
    row.saved = values.raw;
    row.inputs.forEach((input, index) => {
      if (!editing) setValue(input, values.fields[index]);
      else input.dataset.initialValue = values.fields[index];
    });
    const draft = first ? restoreRowDraft(row) : null;
    if (draft) changed = draft.base !== row.saved;
    if ((editing || draft) && changed && !row.pending) {
      row.result.setAttribute("role", "status");
      const latest = values.label ? `（最新: ${values.label}）` : "";
      row.result.textContent = `保存値が変わりました${latest}。保存すると入力した値で上書きします。`;
    }
  }

  // pyfltr: allow-comment 同じ従量課金アカウント名で同じ共有先の端末。週予算をその名前の1つの値で持つ版の端末だけをまとめる。
  function budgetHosts(key, host) {
    const rowOf = name => {
      const row = ready(name) && data(name).settings[key]?.account_row;
      return row && data(name).shared_identity ? JSON.stringify([data(name).shared_identity, row.key]) : null;
    };
    const wanted = rowOf(host);
    return wanted ? state.names.filter(name => rowOf(name) === wanted) : [host];
  }

  // pyfltr: allow-comment アカウントの値があればその値、無ければ判定と同じく端末の値の最小値を持つ項目を返す。
  // pyfltr: allow-comment 実効値は、一時指定か環境変数で上書きした端末があれば最小値にする。
  function budgetItem(key, hosts, field) {
    const items = hosts.map(host => data(host).settings[key]);
    const amount = item => item[field] === "unlimited" ? Infinity : Number(item[field]);
    const shared = field === "saved" || !items.some(overridden) ? items.find(item => item.account_row.saved) : undefined;
    return shared ?? items.reduce((least, item) => amount(item) < amount(least) ? item : least);
  }

  function rowItem(row, key) {
    const item = data(row.host)?.settings?.[key];
    const hosts = budgetHosts(key, row.host);
    row.expected = item?.saved;
    row.peers = hosts;
    return hosts.length > 1 ? {...item, saved: budgetItem(key, hosts, "saved").saved} : item;
  }

  function budgetNotes(row, key) {
    const items = row.peers.map(host => [host, data(host).settings[key]]);
    return items.filter(([, item]) => overridden(item) || item.error).map(([host, item]) =>
      item.error ? `${hostLabel(host)}: ${item.error}` : `${hostLabel(host)}の実効値: ${valueLabel(key, item, item.effective)}（${publicSource(item.source)}）`);
  }

  function settingRowValues(key, item) {
    const field = item.array ? arrayText(item.saved) : item.saved ?? "";
    return {raw: item.saved, fields: [field], label: valueLabel(key, item, item.saved)};
  }

  function fillSettingRow(row, key) {
    if (hostUnavailable(row)) return;
    const item = rowItem(row, key);
    const value = row.element.querySelector(".settings-host-value");
    const notes = [];
    if (!item) {
      value.append(element("span", "このホストのatkにはない設定です", "secondary-text"));
    } else if (item.invalid_local) {
      value.append(element("span", "この端末のconfig.jsonに無効な値があります。端末の設定ファイルを修正してください。", "settings-host-error"));
    } else if (item.read_only) {
      value.append(element("span", valueLabel(key, item, item.effective)));
      if (!item.stage) notes.push(...valueNotes(row, key, item));
    } else {
      const multiline = item.stage || item.environment || item.multiline || item.array || (!item.choices && (item.saved?.length ?? 0) > 48);
      const input = control(item.choices, multiline);
      input.addEventListener("focus", () => input.scrollIntoView({block: "nearest"}));
      if (item.secret) {
        input.type = "password";
        input.autocomplete = "off";
      }
      if (key === "serve_port") input.inputMode = "numeric";
      row.element.querySelector("label").htmlFor = input.id;
      const format = isProtectionSetting(key) ? row.item.details.firstElementChild : null;
      input.setAttribute("aria-describedby", [row.item.description.id, format?.id, row.result.id].filter(Boolean).join(" "));
      value.append(input);
      if (item.stage) {
        const picker = control([]);
        picker.setAttribute("aria-label", "候補を追加");
        const edit = text => {
          input.value = text;
          input.dispatchEvent(new Event("input", {bubbles: true}));
          input.focus();
        };
        picker.addEventListener("change", () => {
          if (picker.value) edit([input.value, picker.value].filter(Boolean).join(","));
          picker.value = "";
        });
        const clear = button("設定を削除", () => edit(""), "button-secondary");
        value.append(picker, clear);
        row.stageControls = {picker, clear};
      }
      row.inputs = [input];
      row.saved = undefined;
      row.secret = Boolean(item.secret || item.environment);
      reconcileInputs(row, settingRowValues(key, item));
      notes.push(...valueNotes(row, key, item));
    }
    showNote(row, notes);
  }

  function stageNotes(row, item) {
    const {picker, clear} = row.stageControls;
    const {origin, candidates, error} = item.stage;
    const choices = Object.entries(data(row.host).model_catalogs ?? {}).flatMap(([engine, catalog]) =>
      Object.entries(catalog ?? {}).flatMap(([model, levels]) =>
        levels?.length ? levels.map(level => engine + ":" + model + "/" + level) : [engine + ":" + model]));
    const automatic = origin === "initial" || origin === "decision";
    if (automatic && candidates) choices.unshift(candidates);
    const signature = JSON.stringify(choices);
    if (picker.dataset.signature !== signature) {
      picker.replaceChildren(new Option("候補を追加", ""), ...[...new Set(choices)].map(text => new Option(text, text)));
      picker.dataset.signature = signature;
      picker.hidden = !choices.length;
    }
    clear.hidden = !item.saved;
    if (error) return [error];
    if (origin === "explicit") return ["環境変数で上書き: " + candidates];
    if (origin === "temporary") return ["一時指定で上書き: " + candidates];
    if (!automatic) return origin === "user" && candidates !== item.saved ? ["このホストの候補: " + candidates] : [];
    if (!item.saved) return ["現在の候補: " + candidates];
    const label = origin === "initial" ? "初回の自動選定候補: " : "期間配分による候補: ";
    return [label + candidates];
  }

  function valueNotes(row, key, item) {
    if (item.stage) return stageNotes(row, item);
    if (isProtectionSetting(key)) return [item.error];
    if (row.peers.length > 1) return budgetNotes(row, key);
    const notes = [];
    const running = row.host ? undefined : data("")?.listen?.[key];
    const hasRunning = running?.[0] != null;
    if (hasRunning && valueLabel(key, item, running[0]) !== valueLabel(key, item, item.effective ?? item.saved)) notes.push(`実行中: ${valueLabel(key, item, running[0])}`);
    if (item.effective == null) {
      notes.push("実効値: 不明");
    } else if (item.saved != null && item.saved !== item.effective || overridden(item)) {
      notes.push(`実効値: ${valueLabel(key, item, item.effective)}（${publicSource(item.source)}）`);
    }
    if (item.error) notes.push(item.error);
    return notes;
  }

  function showNote(row, notes) {
    row.note.textContent = notes.filter(Boolean).join(" ");
    row.note.hidden = !row.note.textContent;
  }

  function refreshRowValues(row, key) {
    const item = rowItem(row, key);
    if (!row.inputs.length || !item || item.read_only || item.invalid_local) {
      fillSettingRow(row, key);
      return;
    }
    reconcileInputs(row, settingRowValues(key, item));
    showNote(row, valueNotes(row, key, item));
  }

  function newSettingRow(record, host, label) {
    const {wrapper} = createSettingsHostRow(host, label);
    const row = createRow(record, host, wrapper);
    row.result.id = `settings-row-result-${nextFieldId()}`;
    row.element.append(row.result, row.note);
    row.payload = () => {
      const [input] = row.inputs;
      const item = data(host).settings[record.key];
      const value = item.array ? JSON.stringify(input.value.split("\n").map(line => line.trim()).filter(Boolean)) : input.value;
      const budget = record.key.endsWith("_payg_weekly_budget_usd");
      return {action: "set", key: record.key, value, expected: row.expected, ...(budget ? {confirm_saved: true} : {})};
    };
    return row;
  }

  function hostsFor(key) {
    if (!data("")?.settings?.[key]) return [];
    if (!sharedWith(key, "")) {
      return state.names.flatMap(name => {
        const hosts = budgetHosts(key, name);
        return hosts[0] === name ? [[name, ...hosts.map(hostLabel)]] : [];
      });
    }
    const others = state.names.filter(name => name && ready(name) && data(name).settings?.[key] && !sharedWith(key, name));
    return [["", "共通"], ...others.map(name => [name, `${name}（共有外）`])];
  }

  function showSharedPeerNotes(record, key, local) {
    const rows = [];
    if (sharedWith(key, "") && !local.stage && !local.secret) {
      for (const host of state.names) {
        if (!host || !ready(host) || !sharedWith(key, host)) continue;
        const peer = data(host).settings[key];
        if (peer.stage || peer.secret) continue;
        const source = publicSource(peer.source);
        if (peer.effective === local.effective && source === publicSource(local.source)) continue;
        const effective = peer.effective == null ? "不明" : `${valueLabel(key, peer, peer.effective)}（${source}）`;
        rows.push(element("li", `${hostLabel(host)}の実効値: ${effective}`));
      }
    }
    setPeerNotes(record, rows);
  }

  function setPeerNotes(record, rows) {
    record.peerNotes.replaceChildren(...rows);
    record.peerNotes.hidden = !rows.length;
  }

  function hostSummary(values) {
    const groups = new Map();
    for (const [label, text, isDefault] of values) {
      if (!groups.has(text)) groups.set(text, []);
      if (!isDefault) groups.get(text).push(label);
    }
    if (groups.size <= 1) return values[0]?.[1] ?? "";
    return [...groups].filter(([, labels]) => labels.length)
      .map(([text, labels]) => labels.join("・") + ": " + text).join("\n");
  }

  function summaryValue(key) {
    const parts = [];
    for (const [host, ...names] of hostsFor(key)) {
      const label = names.join("・");
      if (!data(host)?.settings) continue;
      const hosts = budgetHosts(key, host);
      const item = hosts.length > 1 ? budgetItem(key, hosts, "effective") : data(host).settings[key];
      if (!item) continue;
      const running = host ? undefined : data("").listen?.[key];
      let text = (item.stage && item.saved) || (item.stage?.candidates ?? valueLabel(key, item, item.effective));
      if (running && String(running[0]) !== item.effective) text = `${running[0]}（次回起動: ${text}）`;
      parts.push([label, text, text === valueLabel(key, item, item.default)]);
    }
    return hostSummary(parts);
  }

  function newRecord(key, title, searchText) {
    const block = element("details", "", "settings-row ui-disclosure-row");
    const {summary, current, unsaved} = createRowSummary(title);
    const body = element("div", "", "settings-row-body ui-disclosure-row-body");
    const description = element("p", "", "secondary-text setting-description");
    description.id = `settings-description-${nextFieldId()}`;
    summary.setAttribute("aria-describedby", description.id);
    const rows = element("div", "", "settings-host-rows ui-field-grid");
    const form = element("form", "", "settings-item-form");
    const outcome = element("p", "", "settings-item-result");
    outcome.setAttribute("role", "status");
    const submit = element("button", "保存", "button-primary");
    submit.type = "submit";
    submit.setAttribute("aria-disabled", "true");
    const footer = element("div", "", "form-actions settings-form-actions");
    footer.append(outcome, submit);
    form.append(rows, footer);
    const defaultValue = element("p", "", "settings-default-value secondary-text");
    defaultValue.hidden = true;
    const peerNotes = element("ul", "", "settings-shared-peer-notes secondary-text");
    peerNotes.hidden = true;
    body.append(description, defaultValue, form, peerNotes);
    block.append(summary, body);
    const record = {key, block, summary, current, unsaved, description, defaultValue, peerNotes, rows, form, footer, outcome, submit,
      details: element("div", "", "settings-setting-details ui-field secondary-text"), hostRows: new Map(), searchText};
    defaultValue.after(record.details);
    record.collect = () => [...record.hostRows.values()];
    form.addEventListener("submit", async event => {
      event.preventDefault();
      const rows = record.collect();
      // 保存済みの値へ戻した行の古い失敗は、新しい操作の結果と取り違えるため消す。他の行の未解消の失敗は残す。  pyfltr: allow-comment
      for (const row of rows) {
        if (!rowDirty(row) && row.result.getAttribute("role") === "alert") row.result.textContent = "";
      }
      const savable = rows.filter(rowSavable);
      if (savable.length && await confirmPasskeys(savable, data) && await confirmPublisher(savable)) actions.save(savable);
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

  function showDefaultValue(record, key, item) {
    const baseline = record.defaultValue;
    baseline.hidden = Boolean(isProtectionSetting(key) || item.stage || item.secret || item.default == null || item.default === "");
    baseline.textContent = baseline.hidden ? "" : `既定値: ${valueLabel(key, item, item.default)}`;
  }

  // 登録を足す必要があるかを見て分かるよう、自動で集めた名前も値を出さずに並べる。  pyfltr: allow-comment
  function protectedNames() {
    const states = {
      short: "短いため伏せられない", ordinary: "普通の語やパスのため伏せていない", unset: "この端末では未設定",
    };
    const nodes = [];
    for (const host of state.names) {
      const found = data(host)?.protected;
      if (!found) continue;
      const list = element("ul", "", "settings-protected-names");
      list.dataset.protectedHost = host;
      list.append(...found.names.map(({name, state: kind}) =>
        element("li", states[kind] ? `${name}（${states[kind]}）` : name)));
      nodes.push(element("p", `守る対象の名前: ${hostLabel(host)}`), list);
      if (found.problems.length) nodes.push(element("p", `読めない設定: ${found.problems.join("、")}`, "settings-host-error"));
    }
    if (nodes.length) nodes.push(element("p", "会話だけにある環境変数は、ここに出なくても同じ条件で伏せる。"));
    return nodes;
  }

  function updateDetails(record, key, item) {
    const lines = [];
    if (item.format && !item.choices?.length && key !== "serve_port") lines.push(item.format);
    showDefaultValue(record, key, item);
    const timing = reflection(key, item, data(""));
    if (timing) lines.push(`反映: ${timing}`);
    if (item.environment && item.import_status) lines.push(item.import_status);
    const nodes = lines.map(line => element("p", line));
    if (isProtectionSetting(key) && item.format) nodes[0].id = `settings-format-${key}`;
    if (key === "protected_env_names") nodes.push(...protectedNames());
    record.details.replaceChildren(...nodes);
  }

  function reconcileSetting(key) {
    const local = data("").settings[key];
    const record = ensureSettingRecord(key, local);
    updateDetails(record, key, local);
    const wanted = hostsFor(key);
    const keep = new Set(wanted.map(([host]) => host));
    // pyfltr: allow-comment 共有の判明などで行がまとまる時、消える行にあったフォーカスを、まとめた先の行の入力欄へ移す。
    // pyfltr: allow-comment 週予算を1つの欄にまとめた時は、入力中の値もまとめた欄へ移す。
    const drafts = [];
    let lostFocus;
    for (const [host, row] of record.hostRows) {
      if (!keep.has(host)) {
        if (row.element.contains(document.activeElement)) lostFocus = host;
        if (!row.pending && rowDirty(row)) drafts.push([host, row, document.activeElement === row.inputs[0]]);
        row.element.remove();
        record.hostRows.delete(host);
      }
    }
    for (const [index, [host, ...names]] of wanted.entries()) {
      const label = names.join("・");
      let row = record.hostRows.get(host);
      if (!row) {
        row = newSettingRow(record, host, label);
        record.hostRows.set(host, row);
        fillSettingRow(row, key);
      } else refreshRowValues(row, key);
      // pyfltr: allow-comment 見出しだけが変わる行（端末名から「共通」へ、週予算の端末がまとまる時）は作り直さず、入力欄とフォーカスを保つ。
      setHostCaption(row.element.querySelector("label"), names);
      place(record.rows, row.element, index);
    }
    for (const [host, {inputs: [input], draftKey}, focused] of drafts) {
      const row = record.hostRows.get(budgetHosts(key, host)[0]);
      if (!row?.inputs.length || rowDirty(row)) continue;
      row.inputs[0].value = input.value;
      row.inputs[0].dispatchEvent(new Event("input", {bubbles: true}));
      forgetDraft(draftKey);
      if (focused) row.inputs[0].focus();
    }
    if (lostFocus !== undefined && !record.rows.contains(document.activeElement)) {
      const target = record.hostRows.get(budgetHosts(key, lostFocus)[0]) ?? record.hostRows.get(wanted[0]?.[0]);
      target?.inputs[0]?.focus({preventScroll: true});
    }
    showSharedPeerNotes(record, key, local);
    record.block.toggleAttribute("data-shared", sharedWith(key, ""));
    record.current.textContent = summaryValue(key);
    record.submit.hidden = ![...record.hostRows.values()].some(row => row.inputs.length);
  }

  function reconcileAccounts() {
    const key = "codex_auto_reset";
    const groups = new Map();
    for (const host of state.names) {
      const snapshot = data(host);
      const usage = snapshot?.usage_display;
      const id = usage?.accounts?.codex?.key;
      const item = usage?.account_settings?.codex?.find(item => item.key === key);
      if (!id || !item) continue;
      // pyfltr: allow-comment 旧版の端末は現在のアカウントの利用枠から名前を取る。
      const account = snapshot.usage?.find(window => window.engine === "codex")?.account;
      const name = snapshot.codex_account || (account ? "codex:" + account : hostLabel(host));
      if (!groups.has(id)) groups.set(id, {name, hosts: new Map()});
      groups.get(id).hosts.set(host, item);
    }
    for (const [id, record] of accounts) {
      if (!groups.has(id)) {
        record.group.remove();
        accounts.delete(id);
      }
    }
    for (const [id, {name, hosts}] of groups) {
      let record = accounts.get(id);
      if (!record) {
        const item = hosts.values().next().value;
        record = newRecord(key, key, [name, key, item.description].join(" ").toLowerCase());
        record.block.dataset.setting = key;
        record.block.dataset.search = record.searchText;
        record.description.textContent = item.description;
        record.group = element("div", "", "account-settings ui-subsection");
        record.group.append(element("h4", name, "section-heading"), record.block);
        sections.get("usage").append(record.group);
        accounts.set(id, record);
      }
      // pyfltr: allow-comment 同じ共有先の同じアカウントは一度だけ書き、共有外の端末は個別に編集する。
      showDefaultValue(record, key, data("").settings[key]);
      const shared = new Set([...hosts.keys()].filter(host => sharedWith("account_settings", host)));
      const first = shared.values().next().value;
      const peerNotes = [];
      const reference = first === undefined ? null : accountEffective(hosts.get(first));
      for (const host of shared) {
        if (host === first || !ready(host)) continue;
        const effective = accountEffective(hosts.get(host));
        if (effective !== reference) peerNotes.push(element("li", `${hostLabel(host)}の実効値: ${effective}`));
      }
      setPeerNotes(record, peerNotes);
      const values = [];
      for (const [host, item] of hosts) {
        if (shared.has(host) && host !== first) continue;
        const names = shared.has(host) && shared.size > 1 ? [...shared].map(hostLabel) : [hostLabel(host)];
        const label = names.join("・");
        values.push([label, item.value, item.value === data("").settings[key].default]);
        let row = record.hostRows.get(host);
        if (!row) {
          row = newSettingRow(record, host, label);
          const input = control(["", ...item.choices], false, {"": "未設定（保存値を削除）"});
          row.element.querySelector("label").htmlFor = input.id;
          input.setAttribute("aria-describedby", record.description.id + " " + row.result.id);
          row.element.querySelector(".settings-host-value").append(input);
          row.inputs = [input];
          row.draftKey = `setting:${host}:${key}:${id}`;
          row.payload = () => ({action: "account-setting", engine: "codex", account_key: id, key, value: input.value || null});
          record.hostRows.set(host, row);
        }
        setHostCaption(row.element.querySelector("label"), names);
        const saved = item.origin === "account" ? item.value : "";
        reconcileInputs(row, {raw: saved, fields: [saved], label: item.value});
        const prefix = host === first && peerNotes.length ? `${hostLabel(host)}の` : "";
        showNote(row, [`${prefix}実効値: ${accountEffective(item)}`]);
        place(record.rows, row.element, values.length - 1);
      }
      for (const [host, row] of record.hostRows) {
        if (!hosts.has(host) || shared.has(host) && host !== first) {
          row.element.remove();
          record.hostRows.delete(host);
        }
      }
      record.current.textContent = hostSummary(values);
    }
  }

  const reconcileRepositories = createRepositorySection({
    sections, repositories, data, ready, getState: () => state, newRecord, reconcileInputs, actions,
  });
  const {renderTemporary} = createOverrideSections({
    sections, temporaries, data, ready, getState: () => state, actions,
  });

  const passkeyCard = createPasskeyCard({getState: () => state, data, actions});

  function renderWarnings() {
    const group = sections.get("connections");
    for (const old of group.querySelectorAll("[data-provider-warning]")) old.remove();
    const heading = group.querySelector(".settings-section-heading");
    for (const host of [...state.names].reverse()) {
      for (const warning of data(host)?.provider_warnings ?? []) {
        const line = element("p", `${hostLabel(host)}: ${warning.message}`, "ui-notice");
        line.dataset.tone = "warning";
        line.dataset.providerWarning = host;
        heading.after(line);
      }
    }
  }

  const banner = element("div", "", "ui-notice ui-stack settings-host-failures");
  banner.dataset.tone = "warning";
  banner.dataset.hostFailures = "";
  // ホストごとの行を使い回し、再取得の間も押したボタンを残してフォーカスを保つ。 pyfltr: allow-comment
  const failureLines = new Map();
  function failureLine(host) {
    if (failureLines.has(host)) return failureLines.get(host);
    const line = element("p", "", "ui-split");
    line.dataset.failedHost = host;
    const retry = button("再取得", () => {
      if (retry.getAttribute("aria-disabled") !== "true") actions.retryHost(host);
    }, "button-secondary");
    retry.setAttribute("aria-label", `${hostLabel(host)}の設定を再取得`);
    line.append(element("span"), retry);
    failureLines.set(host, line);
    return line;
  }
  function leaveFailures(lines) {
    if (!lines.some(line => line.contains(document.activeElement))) return;
    const heading = banner.closest("section")?.querySelector(".settings-section-heading h3");
    if (heading) {
      heading.tabIndex = -1;
      heading.focus();
    }
  }
  function renderHostFailures() {
    const failures = state.names.filter(host => {
      const entry = host && state.entries.get(host);
      return entry && (entry.state === "error" || entry.retrying);
    });
    const stale = [...failureLines].filter(([host]) => !failures.includes(host));
    if (!failures.length) {
      leaveFailures(stale.map(([, line]) => line));
      banner.remove();
      banner.replaceChildren();
      failureLines.clear();
      return;
    }
    const group = [...sections.values()].find(section => !section.hidden);
    if (group) {
      const heading = group.querySelector(".settings-section-heading");
      if (heading.nextElementSibling !== banner) heading.after(banner);
    } else if (banner.parentNode !== content) content.prepend(banner);
    leaveFailures(stale.map(([, line]) => line));
    for (const [host, line] of stale) {
      line.remove();
      failureLines.delete(host);
    }
    failures.forEach((host, index) => {
      const entry = state.entries.get(host);
      const line = failureLine(host);
      line.firstChild.textContent = `${hostLabel(host)}: ${entry.reason}`;
      setBusy(line.lastChild, Boolean(entry.retrying));
      if (banner.children[index] !== line) banner.insertBefore(line, banner.children[index] ?? null);
    });
  }

  let pathRecords = new Map();
  function renderPaths() {
    const group = sections.get("other");
    const keys = new Set(state.names.flatMap(host => Object.keys(data(host)?.paths ?? {})));
    for (const key of keys) {
      let block = pathRecords.get(key);
      if (!block) {
        block = element("details", "", "settings-row ui-disclosure-row");
        block.dataset.path = key;
        block.dataset.search = key;
        block.append(createRowSummary(key).summary, element("div", "", "settings-row-body ui-disclosure-row-body"));
        pathRecords.set(key, block);
        group.append(block);
      }
      const values = state.names.filter(host => data(host)?.paths?.[key]).map(host => [hostLabel(host), data(host).paths[key]]);
      block.querySelector(".settings-current-values").textContent = hostSummary(values);
      block.querySelector(".settings-row-body").replaceChildren(...values.map(([host, value]) => element("p", `${host}: ${value}`)));
    }
  }

  function render(next) {
    state = next;
    ensureSections();
    const local = data("");
    document.getElementById("settings-loading").hidden = Boolean(local?.settings) || state.entries.get("").state !== "loading";
    if (!local?.settings) {
      showGroup();
      return;
    }
    const keys = Object.keys(local.settings);
    const payg = keys.filter(key => /_payg_(account|weekly_budget_usd)$/.test(key)).sort();
    for (const key of [...payg, ...keys.filter(key => !payg.includes(key))]) {
      if (local.settings[key].account_setting || resetSettings.has(key) || key === "repositories") continue;
      reconcileSetting(key);
    }
    reconcileAccounts();
    reconcileRepositories();
    if (items.has("serve_auth")) passkeyCard.render(items.get("serve_auth").block);
    ensureGlatasksCard();
    void refreshGlatasksStatus();
    renderWarnings();
    renderPaths();
    for (const host of state.names) renderTemporary(host);
    let previous = null;
    for (const host of state.names) {
      const block = temporaries.get(host);
      if (!block) continue;
      if (previous && previous.nextElementSibling !== block) previous.after(block);
      previous = block;
    }
    for (const [host, block] of temporaries) if (!state.names.includes(host)) {
      block.remove();
      temporaries.delete(host);
    }
    actions.changed();
  }

  function allRows() {
    return [...items.values(), ...accounts.values(), ...repositories.values()].flatMap(record =>
      [record.sharedRow, record.publisherRow, ...record.hostRows.values()].filter(Boolean));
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
    content.dataset.searching = String(searching);
    const guide = sections.get(active)?.querySelector(".settings-guide");
    if (guide) {
      compactGuide.href = guide.href;
      compactGuide.title = guide.title;
      compactGuide.setAttribute("aria-label", guide.title);
    }
    categoryOptions = controls.flatMap((control, index) =>
      available[index] ? [new Option(control.textContent, control.dataset.group)] : []);
    updateCategories();
    renderHostFailures();
    navigation.hidden = searching || !available.some(Boolean);
  }

  return {
    render, showGroup, allRows,
    records: () => [...items.values(), ...accounts.values(), ...repositories.values()],
    setActiveGroup(id) {
      if (GROUPS.some(([group]) => group === id)) activeGroup = id;
    },
  };
}
