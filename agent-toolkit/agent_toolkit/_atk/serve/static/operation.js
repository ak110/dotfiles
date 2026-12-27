import {RESENDING, setBusy, textWithIdentifiers} from "./common.js";

// 操作の結果の色（data-tone）・読み上げ（role）・文は、必ずここを通して変える。
// 枠の要る場所は`ui-notice`、欄の行や保存ボタンの横のように高さを変えない場所は`ui-result`を付ける。
// pyfltr: allow-comment(判断の理由)
export function writeResult(output, message, tone = "") {
  output.hidden = !message;
  if (message && tone) output.dataset.tone = tone;
  else delete output.dataset.tone;
  output.setAttribute("role", message && tone === "error" ? "alert" : "status");
  if (tone !== "progress") {
    output.replaceChildren(...textWithIdentifiers(message));
    return;
  }
  if (output.firstElementChild?.matches(".inline-loading") && output.textContent === message) return;
  const progress = document.createElement("span");
  progress.className = "inline-loading";
  progress.textContent = message;
  output.replaceChildren(progress);
}

export function showResult(output, message, tone = "") {
  writeResult(output, message, tone);
  if (message && output.closest("details, section")?.contains(document.activeElement)) output.scrollIntoView({block: "nearest"});
}

export function resultElement(className) {
  const output = document.createElement("p");
  output.className = `ui-result ${className}`;
  writeResult(output, "");
  return output;
}

export function createOperation(output, {changed = () => {}} = {}) {
  let pressed = null;
  const press = button => {
    setBusy(button ?? pressed, Boolean(button));
    pressed = button;
    changed(button);
  };
  const operation = {
    show: (message, tone) => showResult(output, message, tone),
    get running() { return pressed !== null; },
    // `send`は`settleAnswer`と同じ形の結果を返す。
    // `place`は、確認ダイアログの中など、送り直しの知らせと結果を出す場所を今の表示から選ぶ。
    // pyfltr: allow-comment(判断の理由)
    async run(button, send, texts = {}) {
      if (pressed) return null;
      const show = (message, tone) => showResult(texts.place?.() ?? output, message, tone);
      press(button);
      show("");
      const outcome = await send(() => show(RESENDING, "warning"));
      operation.finish(outcome, texts);
      return outcome;
    },
    // 途絶えた操作の結果を後から控えで確かめた時も、ここから示す。
    // `done`がnullを返すと、画面を移るまで処理中のままにする。
    // pyfltr: allow-comment(判断の理由)
    finish(outcome, {place = () => output, done = () => "", failed = message => showResult(place(), message, "error")} = {}) {
      const release = () => { if (pressed) press(null); };
      if (outcome.state !== "done") {
        release();
        showResult(place(), "");
        failed(outcome.message);
        return;
      }
      const result = done(outcome.payload);
      if (result === null) return;
      release();
      const {message, tone} = typeof result === "string" ? {message: result, tone: "success"} : result;
      showResult(place(), message, tone);
    },
  };
  return operation;
}
