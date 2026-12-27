import {formatCliTime} from "./common.js";
import {confirmAction} from "./confirm_dialog.js";
import {createDraftOffer, draftInField, focusRestored, hasRestorableValues, leaveField, readDraft, restoreValues, storeValues} from "./drafts.js";
import {holdFocus, itemsWith} from "./focus_keeper.js";
import {button, control, createRowSummary, element, hostLabel, onItemClose, setValue} from "./settings_parts.js";

export function createOverrideSections({sections, temporaries, data, ready, actions}) {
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
      [key, item.temporary, item.read_only, item.effective, item.error])]);
    const active = document.activeElement;
    if (block && (block.dataset.signature === signature || (block.contains(active) && active.matches("input, select, textarea")))) return;
    const replacement = element("details", "", "settings-row ui-disclosure-row");
    replacement.dataset.temporaryHost = host;
    replacement.dataset.signature = signature;
    replacement.open = block?.open ?? false;
    let {values} = hostData.temporary;
    const {until: deadline, errors = {}} = hostData.temporary;
    const reserveKey = "claude_weekly_reserve";
    const {summary, current: count} = createRowSummary(hostLabel(host));
    const showCount = () => {
      const size = Object.keys(values).length;
      count.textContent = size ? `${size}件` : "なし";
    };
    showCount();
    replacement.append(summary);
    const body = element("div", "", "settings-row-body ui-disclosure-row-body");
    const reserveError = errors.claude_weekly_reserve_until;
    if (reserveError) body.append(element("p", reserveError, "settings-host-error"));
    const shownRelease = block?.querySelector(".settings-temporary-release")?.textContent;
    const released = Object.hasOwn(values, reserveKey);
    if (!errors.claude_weekly_reserve_until && (released || shownRelease)) {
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
    const output = block?.querySelector(".settings-item-result") ?? element("p", "", "settings-item-result");
    if (!output.hasAttribute("role")) output.setAttribute("role", "status");
    if (errors.claude_weekly_reserve_until && released) {
      const actionsRow = element("div", "", "form-actions");
      actionsRow.append(button("claude_weekly_reserveを解除", () => {
        void actions.run(host, {action: "temporary-remove", key: reserveKey}, output, "解除");
      }, "button-secondary"));
      body.append(actionsRow);
    }
    if (keys.length) {
      const form = element("form", "", "settings-temporary-form ui-stack");
      form.addEventListener("input", () => {
        if (output.getAttribute("role") === "status") output.textContent = "";
      });
      const keyField = control([]);
      keyField.dataset.viewOnly = "";
      const showKeys = () => {
        const selected = keyField.value;
        keyField.replaceChildren();
        const current = element("optgroup");
        current.label = errors.until ? "期限を読めない一時指定" : "有効な一時指定";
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
      // 選んだkeyが描き直しで先頭へ戻ると、次に押す解除が別の1件を消す。 pyfltr: allow-comment(判断の理由)
      const chosen = block?.open ? block.querySelector(".settings-temporary-form select")?.value : undefined;
      showKeys();
      if (keys.includes(chosen)) keyField.value = chosen;
      const remove = button("選択した1件を解除", () => {
        const key = keyField.value;
        if (Object.hasOwn(values, key)) void actions.run(host, {action: "temporary-remove", key}, output, "解除");
      }, "button-secondary");
      const keyWrapper = element("div", "", "settings-field ui-field ui-field-inline");
      const keyLabel = element("label", "key");
      keyLabel.htmlFor = keyField.id;
      keyWrapper.append(keyLabel, keyField);
      const valueWrapper = element("div", "", "settings-field ui-field ui-field-inline");
      let valueField;
      const valueError = element("p", "", "settings-host-error");
      const showValueError = () => {
        const item = data(host).settings[keyField.value];
        const message = !errors.until && item.source === "一時指定" && valueField.value === valueField.dataset.initialValue && item.error;
        valueError.textContent = message || "";
        valueError.hidden = !message;
        if (message) valueField.setAttribute("aria-describedby", valueError.id);
        else valueField.removeAttribute("aria-describedby");
      };
      const showRemove = () => remove.classList.toggle("settings-reserved", !Object.hasOwn(values, keyField.value));
      const valueControl = key => {
        const setting = hostData.settings[key];
        const input = control(setting.choices, false);
        setValue(input, values[key] ?? setting.effective);
        return input;
      };
      const renderValue = () => {
        showRemove();
        valueField = valueControl(keyField.value);
        const caption = element("label", "value");
        caption.htmlFor = valueField.id;
        valueError.id = `${valueField.id}-error`;
        valueWrapper.replaceChildren(caption, valueField, valueError);
        showValueError();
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
      if (hasShared() && deadline && !errors.until) until.value = formatCliTime(deadline).slice(0, 19);
      setValue(until, until.value);
      const warning = element("p", "", "settings-row-note");
      warning.setAttribute("role", "status");
      warning.id = `${until.id}-warning`;
      until.setAttribute("aria-describedby", warning.id);
      const notice = block?.querySelector(".settings-temporary-form .settings-row-note")?.dataset.notice;
      if (notice) warning.dataset.notice = notice;
      const showWarning = () => {
        showValueError();
        const except = Object.hasOwn(values, reserveKey) ? `（${reserveKey}を除く）` : "";
        warning.textContent = errors.until && !until.value ?
          `${errors.until}今より後の日時を指定するか、一時指定を解除してください。` :
          hasShared() && until.value !== until.dataset.initialValue ?
          `このホストの一時指定すべて${except}の期限を${until.value ? "変更" : "解除"}します。` : "";
        if (warning.textContent) warning.dataset.notice = warning.textContent;
      };
      showWarning();
      until.addEventListener("input", showWarning);
      for (const kind of ["keydown", "input"]) until.addEventListener(kind, () => until.scrollIntoView({block: "nearest"}));
      // 語は`atk config temporary set`の引数にそろえる。 pyfltr: allow-comment(判断の理由)
      const untilLabel = element("label", "until");
      untilLabel.htmlFor = until.id;
      untilWrapper.append(untilLabel, until);
      const submit = element("button", "一時指定を保存", "button-primary");
      submit.type = "submit";
      const footer = element("div", "", "form-actions settings-form-actions");
      footer.append(output, submit);
      const clear = button("一時指定を全解除", async () => {
        const size = Object.keys(values).length;
        if (!size) return;
        if (await confirmAction({title: "全解除の確認", text: `${hostLabel(host)}の一時指定${size}件をすべて解除しますか？指定した値は残りません。`,
          action: "全解除する", danger: true})) void actions.run(host, {action: "temporary-clear"}, output, "解除");
      }, "button-danger settings-form-start form-actions-start");
      const showClear = () => clear.classList.toggle("settings-reserved", !Object.keys(values).length);
      showClear();
      const removal = element("div", "", "form-actions settings-form-actions");
      removal.append(remove);
      const target = element("div", "", "ui-stack");
      target.dataset.density = "compact";
      target.append(keyWrapper, valueWrapper, removal);
      form.append(target, untilWrapper, warning, footer, clear);
      const draftKey = `temporary:${host}`;
      const dirty = () => [valueField, until].some(input => input.value !== input.dataset.initialValue);
      const offer = createDraftOffer(keyWrapper, () => {
        restoreDraft();
        focusRestored([valueField, until]);
      });
      const store = () => {
        if (offer.waiting) {
          if (!dirty()) return;
          offer.replaced();
        }
        storeValues(draftKey, [valueField, until], {
          key: keyField.value, saved: [valueField, until].map(input => input.dataset.initialValue),
        });
        showWarning();
        if (!dirty()) offer.replaced();
      };
      form.addEventListener("input", store);
      const readable = () => {
        const draft = readDraft(draftKey);
        return draft && keys.includes(draft.base.key) ? draft : null;
      };
      const restoreDraft = () => {
        const draft = readable();
        if (!draft) {
          offer.hide();
          return;
        }
        keyField.value = draft.base.key;
        renderValue();
        const latest = [valueField, until].flatMap((input, index) =>
          String(index) in draft.values && input.dataset.initialValue !== draft.base.saved[index] ?
            [`${["value", "until"][index]}: ${(input === until ? input.dataset.initialValue.replace("T", " ") : input.dataset.initialValue) || "なし"}`] : []);
        const changed = latest.length ? `保存値が変わりました（最新: ${latest.join("、")}）。保存すると入力した値で上書きします。` : "";
        offer.restored(restoreValues(draftKey, [valueField, until]) ? changed : "");
        showWarning();
      };
      const offerDraft = () => {
        const draft = readable();
        if (draft && hasRestorableValues(draftKey, [valueControl(draft.base.key), until])) offer.show();
        else offer.hide();
      };
      if (draftInField(draftKey)) restoreDraft();
      else offerDraft();
      let saving = false;
      onItemClose(replacement, () => {
        if (saving || !leaveField(draftKey, [valueField, until])) return;
        keyField.selectedIndex = 0;
        renderValue();
        offerDraft();
        showWarning();
      });
      form.addEventListener("submit", async event => {
        event.preventDefault();
        const change = until.value === until.dataset.initialValue ? {action: "temporary-value"} :
          {action: "temporary", until: until.value ? new Date(until.value).toISOString() : null};
        const submitted = [valueField, until].map(input => [input, input.value]);
        saving = true;
        const saved = await actions.run(host, {...change, key: keyField.value, value: valueField.value}, output);
        saving = false;
        if (!saved || !form.isConnected) return;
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
    const restoreFocus = holdFocus(group, {items: itemsWith("data-temporary-host"), fallback: () => summary});
    if (block) block.replaceWith(replacement);
    else group.append(replacement);
    restoreFocus();
    temporaries.set(host, replacement);
  }

  return {renderTemporary};
}
