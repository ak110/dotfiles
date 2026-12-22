// 取り消せない操作の前に、画面内のダイアログで確かめる。 pyfltr: allow-comment
const dialog = document.getElementById("confirm-dialog");
const heading = document.getElementById("confirm-dialog-heading");
const message = document.getElementById("confirm-dialog-message");
const submit = document.getElementById("confirm-dialog-submit");
const cancel = document.getElementById("confirm-dialog-cancel");

// 確定した時だけtrueを返す。閉じる・Escape・戻るは取り消しとして扱う。 pyfltr: allow-comment
export function confirmAction({title, text, action, danger = false}) {
  heading.textContent = title;
  message.textContent = text;
  submit.textContent = action;
  submit.className = danger ? "button-danger-confirm" : "button-primary";
  dialog.returnValue = "";
  dialog.showModal();
  cancel.focus();
  return new Promise(resolve => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), {once: true});
  });
}

for (const element of [cancel, document.getElementById("confirm-dialog-close")]) element.addEventListener("click", () => dialog.close());
