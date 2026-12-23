import {formatCliTime} from "./common.js";
import {createDraftNotice, readDraft, restoreValues, storeValues} from "./drafts.js";
import {button, control, createRowSummary, element, hostLabel, setValue} from "./settings_parts.js";

// pyfltr: allow-comment 設定画面の一時指定の行を作る。
export function createOverrideSections({sections, temporaries, data, ready, getState, actions}) {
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
    const replacement = element("details", "", "settings-row ui-disclosure-row");
    replacement.dataset.temporaryHost = host;
    replacement.dataset.signature = signature;
    replacement.open = block?.open ?? false;
    let {values} = hostData.temporary;
    const deadline = hostData.temporary.until;
    const reserveKey = "claude_weekly_reserve";
    const {summary, current: count} = createRowSummary(hostLabel(host));
    const showCount = () => {
      const size = Object.keys(values).length;
      count.textContent = size ? `${size}件` : "なし";
    };
    showCount();
    replacement.append(summary);
    const body = element("div", "", "settings-row-body ui-disclosure-row-body");
    // pyfltr: allow-comment この値はkeyの一覧に無く、期限も下の入力欄と別なので、値と期限を1行で示す。
    // pyfltr: allow-comment 解除の後は見せずに場所だけ残し、後続のホストの行を押し上げない。
    const shownRelease = block?.querySelector(".settings-temporary-release")?.textContent;
    const released = Object.hasOwn(values, reserveKey);
    if (released || shownRelease) {
      const until = formatCliTime(hostData.temporary[`${reserveKey}_until`] ?? deadline);
      const text = released ? `${reserveKey}: ${values[reserveKey]}（until: ${until}）` : shownRelease;
      const release = element("p", text, "settings-row-note settings-temporary-release");
      release.classList.toggle("settings-reserved", !released);
      body.append(release);
    }
    const keys = Object.keys(hostData.settings).filter(key => {
      const item = hostData.settings[key];
      return item.temporary && !item.read_only;
    });
    const output = element("p", "", "settings-item-result");
    // pyfltr: allow-comment 保存の後の再描画で行を作り直しても、直前の結果の表示を引き継ぐ。
    const previous = block?.querySelector(".settings-item-result");
    output.setAttribute("role", previous?.getAttribute("role") ?? "status");
    output.textContent = previous?.textContent ?? "";
    if (previous?.classList.contains("settings-long-result")) output.classList.add("settings-long-result");
    if (keys.length) {
      const form = element("form", "", "settings-temporary-form ui-stack");
      form.dataset.density = "compact";
      form.addEventListener("input", () => {
        if (output.getAttribute("role") === "status") output.textContent = "";
      });
      const keyField = control([]);
      keyField.dataset.viewOnly = "";
      const showKeys = () => {
        const selected = keyField.value;
        keyField.replaceChildren();
        const current = element("optgroup");
        current.label = "有効な一時指定";
        const available = element("optgroup");
        available.label = "新規追加";
        for (const key of keys) {
          if (Object.hasOwn(values, key)) current.append(new Option(`${key}: ${values[key]}`, key));
          else available.append(new Option(key, key));
        }
        if (current.children.length) keyField.append(current);
        if (available.children.length) keyField.append(available);
        if (selected) keyField.value = selected;
      };
      showKeys();
      const remove = button("選択した1件を解除", () => {
        const key = keyField.value;
        if (Object.hasOwn(values, key)) void actions.run(host, {action: "temporary-remove", key}, output, "解除しました。");
      }, "button-secondary");
      const keyWrapper = element("div", "", "settings-field ui-field ui-field-inline");
      const keyLabel = element("label", "key");
      keyLabel.htmlFor = keyField.id;
      keyWrapper.append(keyLabel, keyField);
      const valueWrapper = element("div", "", "settings-field ui-field ui-field-inline");
      let valueField;
      const showRemove = () => remove.classList.toggle("settings-reserved", !Object.hasOwn(values, keyField.value));
      const renderValue = () => {
        const setting = hostData.settings[keyField.value];
        showRemove();
        valueField = control(setting.choices, false);
        setValue(valueField, values[keyField.value] ?? setting.effective);
        const caption = element("label", "value");
        caption.htmlFor = valueField.id;
        valueWrapper.replaceChildren(caption, valueField);
      };
      renderValue();
      keyField.addEventListener("change", () => {
        renderValue();
        store();
      });
      const untilWrapper = element("div", "", "settings-field ui-field ui-field-inline");
      const until = control();
      until.type = "datetime-local";
      until.step = "1";
      const hasShared = () => Object.keys(values).some(key => key !== reserveKey);
      if (hasShared() && deadline) until.value = formatCliTime(deadline).slice(0, 19);
      setValue(until, until.value);
      const warning = element("p", "", "settings-row-note");
      warning.setAttribute("role", "status");
      const notice = block?.querySelector(".settings-temporary-form .settings-row-note")?.dataset.notice;
      if (notice) warning.dataset.notice = notice;
      const showWarning = () => {
        const except = Object.hasOwn(values, reserveKey) ? `（${reserveKey}を除く）` : "";
        warning.textContent = hasShared() && until.value !== until.dataset.initialValue ?
          `このホストの一時指定すべて${except}の期限を${until.value ? "変更" : "解除"}します。` : "";
        if (warning.textContent) warning.dataset.notice = warning.textContent;
      };
      until.addEventListener("input", showWarning);
      // pyfltr: allow-comment 語は`atk config temporary set`の引数にそろえる。入力はこのブラウザーの時刻で、保存時に時差付きへ直す。
      const untilLabel = element("label", "until");
      untilLabel.htmlFor = until.id;
      untilWrapper.append(untilLabel, until);
      const submit = element("button", "一時指定を保存", "button-primary");
      submit.type = "submit";
      const footer = element("div", "", "form-actions settings-form-actions");
      footer.append(output, submit);
      // pyfltr: allow-comment 全解除は保存ボタンの下の行の左端に置き、解除する一時指定が無い間は見せない。
      // pyfltr: allow-comment 見せない間も場所は残し、保存や全解除の後に後続のホストの行を押し出さない。
      const clear = button("一時指定を全解除", () => {
        if (Object.keys(values).length) void actions.run(host, {action: "temporary-clear"}, output);
      }, "button-secondary settings-form-start form-actions-start");
      const showClear = () => clear.classList.toggle("settings-reserved", !Object.keys(values).length);
      showClear();
      const removal = element("div", "", "form-actions settings-form-actions");
      removal.append(remove);
      form.append(keyWrapper, valueWrapper, removal, untilWrapper, warning, footer, clear);
      // pyfltr: allow-comment 値と期限の書きかけを、選んだkeyと、書き始めた時の値とともに残す。
      const draftKey = `temporary:${host}`;
      const dirty = () => [valueField, until].some(input => input.value !== input.dataset.initialValue);
      const draftNotice = createDraftNotice(footer, () => {
        for (const input of [valueField, until]) input.value = input.dataset.initialValue;
        store();
        valueField.focus();
      });
      const store = () => {
        storeValues(draftKey, [valueField, until], {
          key: keyField.value, saved: [valueField, until].map(input => input.dataset.initialValue),
        });
        showWarning();
        if (!dirty()) draftNotice.hide();
      };
      form.addEventListener("input", store);
      const draft = readDraft(draftKey);
      if (draft && keys.includes(draft.base.key)) {
        keyField.value = draft.base.key;
        renderValue();
        // pyfltr: allow-comment 書いた欄だけを比べる。書いていない欄は、今の値のまま保存する。
        const latest = [valueField, until].flatMap((input, index) =>
          String(index) in draft.values && input.dataset.initialValue !== draft.base.saved[index] ?
            [`${["value", "until"][index]}: ${(input === until ? input.dataset.initialValue.replace("T", " ") : input.dataset.initialValue) || "なし"}`] : []);
        const changed = latest.length ? `保存値が変わりました（最新: ${latest.join("、")}）。保存すると入力した値で上書きします。` : "";
        if (restoreValues(draftKey, [valueField, until])) draftNotice.show(changed);
        showWarning();
      }
      form.addEventListener("submit", async event => {
        event.preventDefault();
        const change = until.value === until.dataset.initialValue ? {action: "temporary-value"} :
          {action: "temporary", until: until.value ? new Date(until.value).toISOString() : null};
        const submitted = [valueField, until].map(input => [input, input.value]);
        const saved = await actions.run(host, {...change, key: keyField.value, value: valueField.value}, output);
        // pyfltr: allow-comment 入力中は再取得しても行を作り直さない。保存に成功したら、入力欄を残したまま保存済みの表示だけを更新する。
        if (!saved || !form.isConnected) return;
        // pyfltr: allow-comment 行の一部だけを更新したため、次に入力欄を離れて再取得したときは全体を照合し直す。
        delete replacement.dataset.signature;
        values = data(host).temporary.values;
        showCount();
        showKeys();
        showRemove();
        showClear();
        for (const [input, text] of submitted) input.dataset.initialValue = text;
        store();
      });
      body.append(form);
    } else body.append(output);
    replacement.append(body);
    if (block) block.replaceWith(replacement);
    else group.append(replacement);
    if (block?.contains(active)) summary.focus({preventScroll: true});
    temporaries.set(host, replacement);
  }

  return {renderTemporary};
}
