import {BASE_PATH, distinctRepositoryLabel, repositoryShortName} from "./common.js";

// process-loop画面の「介入」。依頼文を入れて、スーパーバイザーの動くホストで`agent-toolkit:intervene`をrun-skillで起動する。  // pyfltr: allow-comment
// 発話を読む妨げにならないよう既定で畳み、開いた時に起動するホストと対象リポジトリを読み直す。  // pyfltr: allow-comment
const details = document.getElementById("process-loop-intervene");
const breakdown = document.getElementById("process-loop-status-details");
const form = document.getElementById("process-loop-intervene-form");
const hostText = document.getElementById("process-loop-intervene-host");
const repository = document.getElementById("process-loop-intervene-repo");
const request = document.getElementById("process-loop-intervene-text");
const reason = document.getElementById("process-loop-intervene-reason");
const fields = document.getElementById("process-loop-intervene-fields");
const result = document.getElementById("process-loop-intervene-result");
const submit = document.getElementById("process-loop-intervene-submit");
const API = `${BASE_PATH}/api/process-loop/intervene`;
let loading = 0;
let sending = false;

function hostLabel(host) {
  return host ? `ホスト${host}` : "serveのホスト";
}

// pyfltr: allow-comment 起動できない間は入力欄を出さず、理由の1行だけを示す（空の選択肢や押せないボタンを並べない）。
function setReason(message) {
  reason.textContent = message ?? "";
  reason.hidden = !message;
  fields.hidden = Boolean(message);
  submit.disabled = Boolean(message) || sending;
}

function showResult(message, ok) {
  result.textContent = message;
  result.classList.toggle("notice-success", ok);
  result.classList.toggle("notice-error", !ok);
  result.hidden = false;
}

async function loadTargets() {
  const current = ++loading;
  setReason("起動するホストと対象リポジトリを確認しています…");
  let data;
  try {
    const response = await fetch(API, {cache: "no-store"});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    data = await response.json();
  } catch (error) {
    if (current === loading) setReason(`起動できるかを確認できません（${error.message}）。「介入」を開き直すと再確認します。`);
    return;
  }
  if (current !== loading) return;
  const selected = repository.value;
  // pyfltr: allow-comment 作業項目画面の選択肢と同じく略称で示し、略称が重なる時だけ識別子を添える。
  const names = data.targets.map(target => repositoryShortName(target.repo, target.short_name));
  const collisions = new Set(names.filter((name, index) => names.indexOf(name) !== index));
  repository.replaceChildren(...data.targets.map((target, index) =>
    new Option(distinctRepositoryLabel(names[index], target.repo, collisions), target.path)));
  if (data.targets.some(target => target.path === selected)) repository.value = selected;
  if (!data.running) {
    setReason("スーパーバイザーが動いていないため起動できません。");
    return;
  }
  hostText.textContent = `${hostLabel(data.host)}で、agent-toolkit:interveneをatk run-skillで起動します。完了の報告は報告用UWIで届きます。`;
  if (data.error) setReason(data.error);
  else if (!data.targets.length) {
    setReason(`${hostLabel(data.host)}に、process-loopが有効で作業ツリーのパスを持つ登録がありません。そのホストで atk config repos set <リポジトリ> --process-loop --path <作業ツリー> を実行します。`);
  } else setReason(null);
}

async function launch(event) {
  event.preventDefault();
  if (sending || submit.disabled) return;
  if (!request.value.trim()) {
    showResult("依頼文を入力してください。", false);
    request.focus();
    return;
  }
  sending = true;
  submit.disabled = true;
  result.hidden = true;
  try {
    const response = await fetch(API, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({path: repository.value, text: request.value}),
    });
    const body = await response.json().catch(() => ({}));
    if (response.status === 202) {
      showResult(`${hostLabel(body.host)}で起動を受け付けました（PID ${body.pid}）。完了の報告は報告用UWIで届きます。`, true);
      request.value = "";
    } else {
      showResult(`起動できませんでした: ${body.error ?? `HTTP ${response.status}`}`, false);
    }
  } catch (error) {
    showResult(`起動できませんでした: ${error.message}`, false);
  } finally {
    sending = false;
    submit.disabled = !reason.hidden;
  }
}

// 内訳と介入は同じ位置に重ねて開くため、一方を開いたら他方を閉じる。  // pyfltr: allow-comment
details.addEventListener("toggle", () => {
  if (!details.open) return;
  breakdown.open = false;
  void loadTargets();
});
breakdown.addEventListener("toggle", () => {
  if (breakdown.open) details.open = false;
});
form.addEventListener("submit", launch);
