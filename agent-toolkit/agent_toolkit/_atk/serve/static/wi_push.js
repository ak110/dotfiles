import {BASE_PATH, ENCRYPTED_TRANSPORT, LEAVING_TRANSPORT, isTransportWorker, setBusy} from "./common.js";
import {api, setGlobalError} from "./wi_feedback.js";
import {byId} from "./wi_state.js";

const route = '/api/web-push';
let registration;
let publicKey;
let subscription;
let pushInitialization;
let busy = false;
const subscriptionRetry = 'WI画面を開き直し、購読状態を確認して再試行してください。';

function request(method, data) {
  return api(route, {method, body: JSON.stringify(data)});
}

async function syncButtons() {
  const subscribe = byId('push-subscribe-button');
  const unsubscribe = byId('push-unsubscribe-button');
  subscription = await registration.pushManager.getSubscription();
  const saved = subscription && await isServerSubscribed(subscription);
  subscribe.hidden = Boolean(saved) || Notification.permission === 'denied';
  unsubscribe.hidden = !subscription;
}

async function isServerSubscribed(subscription) {
  const result = await request('POST', {endpoint: subscription.endpoint, check: true});
  return result.subscribed === true;
}

export function initializePush() {
  pushInitialization ??= setup().catch(() => setGlobalError('Web Pushを準備できませんでした。' + subscriptionRetry));
}

async function setup() {
  const subscribe = byId('push-subscribe-button');
  const unsubscribe = byId('push-unsubscribe-button');
  if (LEAVING_TRANSPORT || !subscribe || !unsubscribe || !window.isSecureContext ||
      !('Notification' in window) || !('serviceWorker' in navigator)) return;

  if (ENCRYPTED_TRANSPORT) {
    // 暗号化した通信のService WorkerがPushの処理を取り込んでいる。自前の登録はそれを置き換えるため行わない。 pyfltr: allow-comment
    registration = await navigator.serviceWorker.ready;
  } else {
    // 暗号化を無効へ戻した端末に残った暗号化のService Workerは、自前の登録で置き換えずに登録を解除して読み直す。 pyfltr: allow-comment
    // 置き換えると、Push用のService Workerは暗号化のService Workerが制御する画面を閉じるまで待機したままになる。 pyfltr: allow-comment
    const current = await navigator.serviceWorker.getRegistration();
    if (isTransportWorker(current?.active)) {
      if (await current.unregister()) location.reload();
      return;
    }
    const installed = await navigator.serviceWorker.register(`${BASE_PATH}/wi-push-worker.js`);
    const ready = await navigator.serviceWorker.ready;
    if (ready.scope !== installed.scope) return;
    registration = ready;
  }
  if (!('PushManager' in window)) return;
  publicKey = (await api(route)).public_key;
  subscribe.addEventListener('click', () => { void changeSubscription(false); });
  unsubscribe.addEventListener('click', () => { void changeSubscription(true); });
  await syncButtons();
}

async function discardSubscription() {
  if (!subscription) return;
  await request('DELETE', {endpoint: subscription.endpoint});
  await subscription.unsubscribe();
}

async function changeSubscription(remove) {
  if (busy) return;
  const buttons = [byId('push-subscribe-button'), byId('push-unsubscribe-button')];
  const pressed = buttons[remove ? 1 : 0];
  const pressedFocused = document.activeElement === pressed;
  busy = true;
  buttons.forEach(button => { button.setAttribute('aria-disabled', 'true'); });
  setBusy(pressed, true);
  try {
    if (remove) {
      subscription = await registration.pushManager.getSubscription();
      await discardSubscription();
    } else {
      // 残っている購読を捨てずに購読すると、同じ宛先がそのまま返るか、鍵が違えば失敗する。 pyfltr: allow-comment
      await discardSubscription();
      // 許可を求める操作は、クリックのユーザー操作が有効なうちに開始する。 pyfltr: allow-comment
      const created = await registration.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: publicKey});
      await request('POST', created.toJSON());
    }
  } catch (error) {
    if (error.outcomeUnknown) {
      setGlobalError(error.message);
      return;
    }
    const failed = remove ? 'Web Pushの購読を解除できませんでした。' : 'Web Pushを購読できませんでした。';
    const next = !remove && (Notification.permission === 'denied' || error?.name === 'NotAllowedError')
      ? 'ブラウザーのこのサイトの通知設定で許可してから、もう一度購読してください。'
      : subscriptionRetry;
    setGlobalError(failed + next);
  } finally {
    try {
      await syncButtons();
    } catch {
      setGlobalError('Web Pushの購読状態を取得できませんでした。' + subscriptionRetry);
    }
    buttons.forEach(button => { setBusy(button, false); });
    busy = false;
    const counterpart = buttons[remove ? 0 : 1];
    if (pressedFocused && pressed.hidden && !counterpart.hidden) counterpart.focus();
  }
}

async function pushHandlesNotifications() {
  try {
    const subscription = await registration.pushManager.getSubscription();
    return Boolean(subscription && await isServerSubscribed(subscription));
  } catch {
    return false;
  }
}

// 画面が自分で出す通知は、再読み込みや終了で画面が消えるとクリックを受け取れず、ブラウザーがサイトの最上位を開く。 pyfltr: allow-comment
// Service Workerの登録から出し、画面が消えた後のクリックもWeb Pushと同じ処理で対象を開く。 pyfltr: allow-comment
export async function showPageNotifications(notices) {
  await pushInitialization;
  if (!registration || await pushHandlesNotifications()) return;
  await Promise.all(notices.map(({title, filename}) => registration.showNotification(title, {
    body: filename, data: {url: './?' + new URLSearchParams({filename})}
  })));
}
