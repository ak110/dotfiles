import {formatCliTime} from "./common.js";
import {button, control, element, hostLabel, setValue} from "./settings_parts.js";

// pyfltr: allow-comment 設定画面の一時指定の行と、工程別モデルのengine-orderの行を作る。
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
    const {values, until: deadline} = hostData.temporary;
    const entries = Object.entries(values);
    const summary = element("summary");
    summary.append(element("strong", hostLabel(host), "settings-row-label"),
      element("span", entries.length ? `${entries.length}件` : "なし", "settings-current-values"));
    replacement.append(summary);
    const body = element("div", "", "settings-row-body");
    const keys = Object.keys(hostData.settings).filter(key => {
      const item = hostData.settings[key];
      return item.temporary && !item.read_only;
    });
    const output = element("p", "", "settings-item-result");
    // pyfltr: allow-comment 保存の後の再描画で行を作り直しても、直前の結果の表示を引き継ぐ。
    const previous = block?.querySelector(".settings-item-result");
    output.setAttribute("role", previous?.getAttribute("role") ?? "status");
    output.textContent = previous?.textContent ?? "";
    if (keys.length) {
      const form = element("form", "", "settings-temporary-form");
      form.addEventListener("input", () => {
        if (output.getAttribute("role") === "status") output.textContent = "";
      });
      const keyField = control([]);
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
      const remove = button("選択した1件を解除", () => {
        const key = keyField.value;
        if (Object.hasOwn(values, key)) void actions.run(host, {action: "temporary-remove", key}, output, `${key}を解除しました。`);
      }, "button-secondary");
      const keyWrapper = element("div", "", "settings-field");
      const keyLabel = element("label", "key");
      keyLabel.htmlFor = keyField.id;
      keyWrapper.append(keyLabel, keyField);
      const valueWrapper = element("div", "", "settings-field");
      let valueField;
      const renderValue = () => {
        const setting = hostData.settings[keyField.value];
        remove.classList.toggle("settings-reserved", !Object.hasOwn(values, keyField.value));
        valueField = control(setting.choices, false);
        setValue(valueField, values[keyField.value] ?? setting.effective);
        const caption = element("label", "value");
        caption.htmlFor = valueField.id;
        valueWrapper.replaceChildren(caption, valueField);
      };
      renderValue();
      keyField.addEventListener("change", renderValue);
      const untilWrapper = element("div", "", "settings-field");
      const until = control();
      until.type = "datetime-local";
      until.step = "1";
      if (entries.length && deadline) until.value = formatCliTime(deadline).slice(0, 19);
      const initialUntil = until.value;
      const warning = element("p", "", "settings-row-note");
      warning.setAttribute("role", "status");
      until.addEventListener("input", () => {
        warning.textContent = entries.length && until.value !== initialUntil ?
          `このホストの一時指定すべての期限を${until.value ? "変更" : "解除"}します。` : "";
      });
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
        if (entries.length) void actions.run(host, {action: "temporary-clear"}, output);
      }, "button-secondary settings-form-start");
      clear.classList.toggle("settings-reserved", !entries.length);
      const removal = element("div", "", "form-actions settings-form-actions");
      removal.append(remove);
      form.append(keyWrapper, valueWrapper, removal, untilWrapper, warning, footer, clear);
      form.addEventListener("submit", event => {
        event.preventDefault();
        const change = until.value === initialUntil ? {action: "temporary-value"} :
          {action: "temporary", until: until.value ? new Date(until.value).toISOString() : null};
        void actions.run(host, {...change, key: keyField.value, value: valueField.value}, output);
      });
      body.append(form);
    } else body.append(output);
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
      // pyfltr: allow-comment 他の*_modelの行と同じラベルと入力欄の2列にし、適用は入力欄の右端の下に置く。
      const field = element("div", "", "settings-field");
      const label = element("label", "共通");
      engineOrderSelect = control([""], false, {"": "未選択"});
      engineOrderSelect.setAttribute("aria-label", "engine-order");
      label.htmlFor = engineOrderSelect.id;
      engineOrderSelect.addEventListener("change", () => {
        engineOrderTouched = true;
        renderEngineOrders();
      });
      engineOrderChanges = element("div", "", "settings-comparison-scroll");
      const output = element("p", "", "settings-item-result");
      output.setAttribute("role", "status");
      engineOrderApply = button("適用", () => {
        if (engineOrderApply.getAttribute("aria-disabled") === "true") return undefined;
        const name = engineOrderSelect.value;
        return actions.run("", {action: "engine-order", engine_order: name}, output, `${name} を保存しました。`);
      });
      engineOrderApply.classList.add("button-primary");
      const footer = element("div", "", "form-actions settings-form-actions");
      footer.append(output, engineOrderApply);
      field.append(label, engineOrderSelect);
      rowBody.append(field, engineOrderChanges, footer);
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
    for (const host of getState().names) {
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

  return {renderTemporary, renderEngineOrders};
}
