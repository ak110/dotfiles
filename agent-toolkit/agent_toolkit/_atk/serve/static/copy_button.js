const COPIED_MS = 2000;
const SVG = "http://www.w3.org/2000/svg";
const deadlines = new Map();
const attempts = new WeakMap();

function copyIcon(ready) {
  const icon = document.createElementNS(SVG, "svg");
  icon.classList.add("app-icon");
  icon.setAttribute("aria-hidden", "true");
  for (const [name, id] of [["ready", ready], ["done", "check"]]) {
    const shape = document.createElementNS(SVG, "use");
    shape.setAttribute(`data-copy-${name}`, "");
    shape.setAttribute("href", `#icon-${id}`);
    icon.append(shape);
  }
  return icon;
}

function showCopied(key, copied) {
  for (const button of document.querySelectorAll(`[data-copy-key="${CSS.escape(key)}"]`)) button.dataset.copied = String(copied);
}

function endCopied(key) {
  deadlines.delete(key);
  showCopied(key, false);
}

export function bindCopyButton(button, {key, label, read, status, fail, icon = "copy"}) {
  button.dataset.copyKey = key;
  button.dataset.copied = String((deadlines.get(key) ?? 0) > Date.now());
  button.replaceChildren(copyIcon(icon));
  button.addEventListener("click", async () => {
    const attempt = {};
    attempts.set(button, attempt);
    const current = () => attempts.get(button) === attempt;
    const refuse = message => {
      if (!current()) return;
      endCopied(key);
      button.setAttribute("data-tooltip-dismissed", "");
      fail(message);
    };
    status.textContent = "";
    fail("");
    let text;
    try {
      text = await read();
    } catch (error) {
      refuse(`${label()}をコピーできません。内容を取得できませんでした（${error.message}）。もう一度コピーしてください。`);
      return;
    }
    if (!current()) return;
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      refuse(`${label()}をコピーできません。ブラウザーのクリップボード権限を確認して、もう一度コピーしてください。`);
      return;
    }
    if (!current()) return;
    const deadline = Date.now() + COPIED_MS;
    deadlines.set(key, deadline);
    showCopied(key, true);
    status.textContent = `${label()}をコピーしました。`;
    setTimeout(() => {
      if (deadlines.get(key) === deadline) endCopied(key);
    }, COPIED_MS);
  });
}

export function resetCopyButton(button) {
  attempts.delete(button);
  endCopied(button.dataset.copyKey);
}
