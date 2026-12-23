import {localhostUrl, signIn, unusableReason} from "./passkey.js";

const bootstrap = JSON.parse(document.getElementById("login-bootstrap").textContent);
const button = document.getElementById("login-button");
const actions = document.getElementById("login-actions");
const guide = document.getElementById("login-guide");
const result = document.getElementById("login-result");
const recovery = document.getElementById("login-recovery");

function explain(...content) {
  actions.hidden = true;
  guide.replaceChildren(...content);
  guide.hidden = false;
}

function showUnusable() {
  const reason = unusableReason();
  const local = localhostUrl();
  const hosts = bootstrap.registered_hosts.join("、");
  const registeredUrl = hosts ? `登録した時のホスト名（${hosts}）のURLで開いてください。` : "";
  if (reason) {
    if (!local) {
      explain(reason, registeredUrl);
      recovery.hidden = false;
      return;
    }
    const link = document.createElement("a");
    link.href = local;
    link.textContent = local;
    explain(reason, "次のURLで開き直してください: ", link);
    link.focus();
  } else if (!bootstrap.registered) {
    explain(`${location.hostname}で登録したパスキーはありません。`, registeredUrl);
    recovery.hidden = false;
  } else button.focus();
}

button.addEventListener("click", async () => {
  if (button.getAttribute("aria-disabled") === "true") return;
  button.setAttribute("aria-busy", "true");
  button.setAttribute("aria-disabled", "true");
  result.textContent = "";
  try {
    await signIn(bootstrap.base_path);
    location.reload();
  } catch (error) {
    result.textContent = error.message;
    recovery.hidden = false;
    button.removeAttribute("aria-busy");
    button.removeAttribute("aria-disabled");
  }
});

actions.inert = false;
actions.removeAttribute("data-starting");
showUnusable();
