import {formatDisplayTime, identifierElement} from "./common.js";
import {button, control, element, hostLabel, setValue} from "./settings_parts.js";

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
    if (hostData.temporary.until) {
      const until = element("p", "until: ");
      until.append(identifierElement(formatDisplayTime(hostData.temporary.until)));
      body.append(until);
    }
    const keys = Object.keys(hostData.settings).filter(key => hostData.settings[key].temporary && !hostData.settings[key].read_only);
    const output = element("p", "", "settings-item-result");
    // pyfltr: allow-comment 保存の後の再描画で行を作り直しても、直前の結果の表示を引き継ぐ。
    const previous = block?.querySelector(".settings-item-result");
    output.setAttribute("role", previous?.getAttribute("role") ?? "status");
    output.textContent = previous?.textContent ?? "";
    if (keys.length) {
      const form = element("form", "", "settings-temporary-form");
      const keyField = control(keys);
      setValue(keyField, keys[0]);
      const keyWrapper = element("div", "", "settings-field");
      const keyLabel = element("label", "key");
      keyLabel.htmlFor = keyField.id;
      keyWrapper.append(keyLabel, keyField);
      const valueWrapper = element("div", "", "settings-field");
      let valueField;
      const renderValue = () => {
        const setting = hostData.settings[keyField.value];
        valueField = control(setting.choices, false);
        setValue(valueField, setting.effective);
        const caption = element("label", "value");
        caption.htmlFor = valueField.id;
        valueWrapper.replaceChildren(caption, valueField);
      };
      renderValue();
      keyField.addEventListener("change", renderValue);
      const untilWrapper = element("div", "", "settings-field");
      const until = control();
      until.type = "datetime-local";
      // pyfltr: allow-comment 語は`atk config temporary set`の引数にそろえる。入力はこのブラウザーの時刻で、保存時に時差付きへ直す。
      const untilLabel = element("label", "until");
      untilLabel.htmlFor = until.id;
      untilWrapper.append(untilLabel, until);
      const submit = element("button", "一時指定を保存", "button-primary");
      submit.type = "submit";
      const footer = element("div", "", "form-actions settings-form-actions");
      footer.append(output, submit);
      // pyfltr: allow-comment 全解除は保存ボタンから離した左端（狭い幅は保存の下の行）に置き、解除する一時指定が無い間は見せない。
      // pyfltr: allow-comment 見せない間も場所は残し、保存や全解除の後に後続のホストの行を押し出さない。
      const clear = button("一時指定を全解除", () => {
        if (entries.length) void actions.run(host, {action: "temporary-clear"}, output);
      }, "button-secondary settings-form-start");
      clear.classList.toggle("settings-reserved", !entries.length);
      footer.prepend(clear);
      form.append(keyWrapper, valueWrapper, untilWrapper, footer);
      form.addEventListener("submit", event => {
        event.preventDefault();
        void actions.run(host, {action: "temporary", key: keyField.value, value: valueField.value,
          until: until.value ? new Date(until.value).toISOString() : null}, output);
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
