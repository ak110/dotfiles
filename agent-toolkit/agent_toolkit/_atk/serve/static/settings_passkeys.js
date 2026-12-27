import {BASE_PATH, SIGNED_IN_PASSKEY, formatDisplayTime} from "./common.js";
import {forgetKept} from "./kept_reads.js";
import {confirmAction} from "./confirm_dialog.js";
import {holdFocus} from "./focus_keeper.js";
import {createOperation, resultElement, showResult, writeResult} from "./operation.js";
import {deletePasskey, localhostUrl, registerPasskey, signOut, unusableReason} from "./passkey.js";
import {button, createRowSummary, element, hostLabel, nextFieldId} from "./settings_parts.js";

const date = seconds => formatDisplayTime(seconds == null ? null : new Date(seconds * 1000), {unknown: "未使用"});
const describe = item => `${item.name}（登録: ${date(item.created_at)}、${item.rp_id}）`;

export async function confirmPasskeys(rows, data) {
  const enabling = rows.filter(row => row.item.key === "serve_auth" && row.payload().value === "true")
    .map(row => [row.host, data(row.host)?.serve_passkeys?.items ?? []]).filter(([, items]) => items.length);
  if (!enabling.length) return true;
  const text = enabling.map(([host, items]) => `${hostLabel(host)}:\n${items.map(item => `・${describe(item)}`).join("\n")}`);
  return confirmAction({
    title: "serve_authを有効にする確認",
    text: `次のパスキーを持つ人だけが画面を使えるようになります。覚えのないものがあれば、先に削除してください。\n\n${text.join("\n\n")}`,
    action: "有効にする",
  });
}

export function createPasskeyCard({getState, data, actions}) {
  const card = element("details", "", "settings-row ui-disclosure-row");
  card.dataset.passkeys = "";
  card.dataset.search = "パスキー passkey ログイン ログアウト 認証 serve_auth";
  const {summary, current} = createRowSummary("パスキー");
  const body = element("div", "", "settings-row-body ui-disclosure-row-body");
  const lists = element("div", "", "ui-stack");
  const removed = resultElement("settings-row-result");
  const form = element("form", "", "settings-item-form");
  const rows = element("div", "", "settings-host-rows ui-field-grid");
  const field = element("div", "", "settings-host-row ui-field");
  const input = element("input");
  input.id = `settings-field-${nextFieldId()}`;
  input.maxLength = 60;
  input.required = true;
  input.autocomplete = "off";
  input.placeholder = "例: 自宅のノートPC";
  const label = element("label", "新しいパスキーの名前");
  label.htmlFor = input.id;
  const value = element("div", "", "settings-host-value ui-cluster");
  value.append(input);
  field.append(label, value);
  rows.append(field);
  const outcome = resultElement("settings-item-result");
  const operation = createOperation(outcome);
  const submit = element("button", "パスキーを登録", "button-primary");
  submit.type = "submit";
  const logout = button("ログアウト", () => void press(logout, async () => {
    await signOut(BASE_PATH);
    await forgetKept();
    location.reload();
  }), "button-secondary settings-form-start form-actions-start");
  logout.hidden = !SIGNED_IN_PASSKEY;
  const footer = element("div", "", "form-actions settings-form-actions");
  footer.append(logout, outcome, submit);
  const guide = element("p", "", "ui-notice");
  guide.dataset.tone = "warning";
  form.append(rows, footer);
  body.append(removed, lists, guide, form);
  card.append(summary, body);
  let failure = null;

  const reason = unusableReason();
  guide.hidden = !reason;
  if (reason) {
    const local = localhostUrl();
    guide.append(reason);
    if (local) {
      const link = element("a", local);
      link.href = local;
      guide.append("登録するには、次のURLで開き直してください: ", link);
    } else guide.append("登録するには、localhostかHTTPSのホスト名のURLで開き直してください。");
    rows.hidden = true;
    submit.hidden = true;
    form.hidden = !SIGNED_IN_PASSKEY;
  }

  function press(control, action, texts) {
    if (operation.running) return null;
    writeResult(removed, "");
    failure = null;
    return operation.run(control, async () => {
      const outcome = await action().then(() => ({state: "done"}), error => ({state: "refused", message: error.message}));
      await actions.reload();
      return outcome;
    }, texts);
  }

  form.addEventListener("submit", event => {
    event.preventDefault();
    void press(submit, async () => {
      await registerPasskey(BASE_PATH, input.value);
      input.value = "";
      for (const stale of card.previousElementSibling.querySelectorAll('[role="alert"]')) writeResult(stale, "");
    }, {done: () => "登録しました。"});
  });

  async function remove(item, control) {
    if (operation.running) return;
    if (!await confirmAction({title: "パスキーの削除の確認", text: `${describe(item)}を削除しますか？このパスキーでログインしているブラウザーもログアウトします。`,
      action: "パスキーを削除", danger: true})) return;
    const outcome = await press(control, () => deletePasskey(BASE_PATH, item.id), {
      failed(message) { failure = {id: item.id, error: message}; },
    });
    if (outcome === null) return;
    draw();
    if (outcome.state === "done") {
      summary.focus();
      showResult(removed, `${item.name}を削除しました。`, "success");
      return;
    }
    const line = lists.querySelector("[data-delete-failed]");
    line?.querySelector("button").focus();
    line?.scrollIntoView({block: "nearest"});
  }

  function hostList(host, {items, error}) {
    const section = element("section", "", "ui-stack");
    section.dataset.density = "compact";
    section.dataset.passkeyHost = host;
    section.append(element("h4", hostLabel(host), "section-heading"));
    if (error) section.append(element("p", error, "settings-host-error"));
    else if (!items.length) section.append(element("p", "登録はありません", "secondary-text"));
    const list = element("ul", "", "ui-list");
    for (const item of items) {
      const line = element("li", "", "ui-row ui-split");
      line.dataset.keepLine = "";
      const text = element("div");
      const facts = element("div", "", "ui-cluster secondary-text");
      facts.append(...[`登録: ${date(item.created_at)}`, `最終使用: ${date(item.last_used_at)}`, `ホスト名: ${item.rp_id}`,
        ...(item.id === SIGNED_IN_PASSKEY && !host ? ["ログイン中"] : [])].map(fact => element("span", fact)));
      text.append(element("strong", item.name), facts);
      line.append(text);
      if (!host) {
        const control = button("削除", () => void remove(item, control), "button-danger");
        control.setAttribute("aria-label", `${item.name}を削除`);
        line.append(control);
      }
      if (!host && failure?.id === item.id) {
        line.dataset.deleteFailed = "";
        const refused = resultElement("settings-row-result");
        writeResult(refused, failure.error, "error");
        text.append(refused);
      }
      list.append(line);
    }
    if (items.length) section.append(list);
    return section;
  }

  let shown = "";
  function render(after) {
    if (after.nextElementSibling !== card) after.after(card);
    draw();
  }

  function draw() {
    const hosts = getState().names.filter(host => data(host)?.serve_passkeys).map(host => [host, data(host).serve_passkeys]);
    const signature = JSON.stringify([hosts, failure]);
    if (signature === shown) return;
    shown = signature;
    current.textContent = hosts.filter(([, found]) => found.error || found.items.length).map(([host, found]) =>
      `${hosts.length > 1 ? `${hostLabel(host)}: ` : ""}${found.error ? "読めません" : `${found.items.length}件`}`).join("\n");
    const restoreFocus = holdFocus(lists, {fallback: () => summary});
    lists.replaceChildren(...hosts.map(([host, found]) => hostList(host, found)));
    if (hosts.length > 1) {
      lists.append(element("p", "別のホストのパスキーの登録と削除は、そのホストのatk serveで行います。", "secondary-text"));
    }
    restoreFocus();
  }

  return {render};
}
