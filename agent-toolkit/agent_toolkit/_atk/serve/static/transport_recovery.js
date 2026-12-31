import {BASE_PATH, ENCRYPTED_TRANSPORT, SERVE_HOST, isTransportWorker, recordTiming} from "./common.js";

const RESTORE_TIMEOUT_MS = 10_000;
let restoring;
export let transportLost = false;

const controlled = () => isTransportWorker(navigator.serviceWorker.controller);

function record(operation, state, started = performance.now()) {
  recordTiming({
    screen: document.body.dataset.screen, operation, kind: "transport",
    trigger: `registration=${state ?? "none"} visibility=${document.visibilityState}`, total_ms: performance.now() - started,
  });
}

// ブラウザーがサイトのデータを消すなどで、開いたままの画面がService Workerから外れることがある。 pyfltr: allow-comment(外部制約)
async function restoreTransport() {
  const {serviceWorker} = navigator;
  const started = performance.now();
  const scope = `${BASE_PATH}/`;
  const {promise, resolve} = Promise.withResolvers();
  const timer = setTimeout(resolve, RESTORE_TIMEOUT_MS);
  serviceWorker.addEventListener("controllerchange", resolve);
  let left;
  const claim = async () => {
    left = await serviceWorker.getRegistration(scope);
    const registration = await serviceWorker.register(`${BASE_PATH}/__transport/sw.js`, {scope});
    // 入れたばかりのService Workerは自分から画面を受け持つ。前からあるものには頼む。 pyfltr: allow-comment(外部制約)
    registration.active?.postMessage({type: "atk-claim"});
    if (!controlled()) await promise;
  };
  try {
    await Promise.race([claim(), promise]);
  } finally {
    clearTimeout(timer);
    serviceWorker.removeEventListener("controllerchange", resolve);
  }
  if (controlled()) record("transport-restore", left?.active?.state, started);
}

// アプリの手前で断られた応答には、アプリが全部の応答に付ける`X-Atk-Assets`がない。 pyfltr: allow-comment(外部制約)
// 断る応答の本文は、暗号化を始めるためのページか、`text/plain`の短い文である。中継サーバーなどのHTMLの403とは、ページが登録する
// Service Workerの場所で見分ける。 pyfltr: allow-comment(外部制約)
async function refusedByTransport(response) {
  if (response.status !== 403 || response.headers.has("X-Atk-Assets")) return false;
  const type = response.headers.get("Content-Type") ?? "";
  if (type.startsWith("text/plain")) return true;
  return type.startsWith("text/html") && (await response.clone().text()).includes(`${BASE_PATH}/__transport/sw.js`);
}

// 外れたまま送ると、内容が暗号化されずに出てから断られるため、送る前に戻す。 pyfltr: allow-comment(判断の理由)
export async function throughTransport(send) {
  if (!ENCRYPTED_TRANSPORT) return send();
  if (!controlled()) {
    restoring ??= restoreTransport().catch(() => {}).finally(() => { restoring = undefined; });
    await restoring;
  }
  if (controlled()) {
    const response = await send();
    transportLost = await refusedByTransport(response);
    if (!transportLost) return response;
    record("transport-refused", navigator.serviceWorker.controller?.state);
  }
  transportLost = true;
  return Response.json({error: `${SERVE_HOST}との暗号化した通信へ戻せません。書きかけがあれば控えてから、画面を読み直してください。`}, {status: 503});
}
