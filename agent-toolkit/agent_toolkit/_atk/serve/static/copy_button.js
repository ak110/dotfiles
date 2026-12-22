// コピーのボタン。全画面で、押したボタンのアイコンを2秒だけチェックに変え、支援技術には読み上げの欄で知らせる。 pyfltr: allow-comment
const COPIED_MS = 2000;
const SVG = "http://www.w3.org/2000/svg";
// 一覧は再読込のたびに行を作り直すため、表示の期限を名前（key）に対応付け、作り直したボタンへ引き継ぐ。 pyfltr: allow-comment
const deadlines = new Map();
// 別の対象へ移った後に届いた前の対象の結果を捨てる。 pyfltr: allow-comment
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

// key: 画面の中でボタンを見分ける名前。label: 何をコピーするか（文に使う）。read: コピーする文を返す（取得に失敗したら例外）。 pyfltr: allow-comment
// status: 結果を読み上げる見えない欄。fail: 失敗の文を押した場所の近くに出す関数（空文字列で消す）。 pyfltr: allow-comment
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
      // 前に成功した印を、失敗の文と並べて残さない。 pyfltr: allow-comment
      endCopied(key);
      // ボタンの吹き出しが、すぐ下に出る失敗の文に重ならないようにする。 pyfltr: allow-comment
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
      // 続けて押した時は、後の操作の期限で戻す。 pyfltr: allow-comment
      if (deadlines.get(key) === deadline) endCopied(key);
    }, COPIED_MS);
  });
}

// 同じボタンのまま別の対象へ移る時に、前の対象の結果を消す。 pyfltr: allow-comment
export function resetCopyButton(button) {
  attempts.delete(button);
  endCopied(button.dataset.copyKey);
}
