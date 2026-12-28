import {RESENDING, setBusy, textWithIdentifiers} from "./common.js";
import {clearSuccess, dismissButton, followFailure, notifySuccess} from "./notice.js";
import {firstControl} from "./focus_keeper.js";

const names = new WeakMap();

// 操作のそばに出す処理中・警告・失敗の色（data-tone）・読み上げ（role）・文は、必ずここを通して変える。成功は`notifySuccess`で右下に出す。
// 枠の要る場所は`ui-notice`、欄の行や保存ボタンの横のように高さを変えない場所は`ui-result`を付ける。
// ×で閉じると`dismiss`を送る。文の元になる状態を別に持つ処理は、これを受けて出し直さないようにする。
// pyfltr: allow-comment(判断の理由)
export function writeResult(output, message, tone = "") {
  output.hidden = !message;
  if (message && tone) output.dataset.tone = tone;
  else delete output.dataset.tone;
  output.setAttribute("role", message && tone === "error" ? "alert" : "status");
  followFailure(output, names.get(output)?.() ?? "", tone === "error" ? message : "");
  if (tone !== "progress") {
    if (!message) {
      output.replaceChildren();
      return;
    }
    const text = document.createElement("span");
    if (output.id) text.id = resultTextId(output);
    text.append(...textWithIdentifiers(message));
    output.replaceChildren(...(message !== RESENDING ? [closeButton(output)] : []), text);
    return;
  }
  if (output.firstElementChild?.matches(".inline-loading") && output.textContent === message) return;
  const progress = document.createElement("span");
  progress.className = "inline-loading";
  progress.textContent = message;
  output.replaceChildren(progress);
}

// 欄の説明に使うid。閉じるボタンの名前を、欄の説明として読ませない。 pyfltr: allow-comment(判断の理由)
export const resultTextId = output => `${output.id}-text`;

function closeButton(output) {
  return dismissButton("ui-notice-dismiss", () => {
    writeResult(output, "");
    output.dispatchEvent(new Event("dismiss"));
  }, () => firstControl(output.closest("details, section, .dialog-body"))?.focus({preventScroll: true}));
}

// 欄が見えない所で失敗した時に、どの操作の結果かを示す名前。 pyfltr: allow-comment(判断の理由)
export function nameResult(output, name) {
  names.set(output, name);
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

// `name`は、文だけではどの操作の結果か分からない時に添える名前。 pyfltr: allow-comment(判断の理由)
export function createOperation(output, {name, changed = () => {}}) {
  let pressed = null;
  nameResult(output, name);
  const press = button => {
    setBusy(button ?? pressed, Boolean(button));
    pressed = button;
    changed(button);
  };
  const clear = () => {
    showResult(output, "");
    clearSuccess(output);
  };
  const operation = {
    clear,
    show: (message, tone) => showResult(output, message, tone),
    get running() { return pressed !== null; },
    // `send`は`settleAnswer`と同じ形の結果を返す。
    // `place`は、確認ダイアログの中など、送り直しの知らせと失敗を出す場所を今の表示から選ぶ。
    // pyfltr: allow-comment(判断の理由)
    async run(button, send, texts = {}) {
      if (pressed) return null;
      const place = () => texts.place?.() ?? output;
      press(button);
      clear();
      showResult(place(), "");
      const outcome = await send(() => showResult(place(), RESENDING, "warning"));
      operation.finish(outcome, texts);
      return outcome;
    },
    // 途絶えた操作の結果を後から控えで確かめた時も、ここから示す。
    // `done`は成功の文を返し、画面の変化だけで伝わる時は空にする。警告は`{message, tone}`で返す。
    // nullを返すと、画面を移るまで処理中のままにする。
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
      if (typeof result !== "string") {
        showResult(place(), result.message, result.tone);
        return;
      }
      showResult(place(), "");
      if (result) notifySuccess({key: output, name: name(), message: result});
    },
  };
  return operation;
}
