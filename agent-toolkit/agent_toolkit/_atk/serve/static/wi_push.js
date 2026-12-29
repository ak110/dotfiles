import {BASE_PATH, ENCRYPTED_TRANSPORT, LEAVING_TRANSPORT, isTransportWorker, readFailure, setBusy} from "./common.js";
import {holdConnections} from "./connection_recovery.js";
import {focusStayedOn} from "./focus_keeper.js";
import {notifySuccess} from "./notice.js";
import {api, reportFailure, resolveFailure, setGlobalError} from "./wi_feedback.js";
import {byId} from "./wi_state.js";

const route = '/api/web-push';
let registration;
let publicKey;
let subscription;
let pushInitialization;
let setupRetried = false;
let busy = false;
let changing;
let checks = Promise.resolve();
let failure = '';
let withheld = [];
const subscriptionRetry = 'WI画面を開き直し、購読状態を確認して再試行してください。';

// Chromiumは、古いService Workerに応答中の要求がある間と、止める途中に要求が届いた時に、新しい方へ切り替えない。
// 暗号化した通信では、更新通知の接続が古い方を通り続けるため、画面を開いている間は替わらない。
// 同じService Workerに頼み直せるのは1回だけなので、開いた直後の要求が落ち着いてから、要求を止めて頼む。
// pyfltr: allow-comment(外部制約)
const REPLACE_RETRY_MS = 3000;
const REPLACE_WAIT_MS = 5000;

function replaceOldWorker(target) {
  const watch = worker => {
    const retryLater = () => {
      if (worker.state === 'installed') setTimeout(retry, REPLACE_RETRY_MS);
    };
    const retry = async () => {
      if (worker.state !== 'installed') return;
      const sw = navigator.serviceWorker;
      const resumed = Promise.withResolvers();
      const timer = setTimeout(resumed.resolve, REPLACE_WAIT_MS);
      sw.addEventListener('controllerchange', resumed.resolve, {once: true});
      void resumed.promise.then(() => {
        clearTimeout(timer);
        sw.removeEventListener('controllerchange', resumed.resolve);
      });
      await holdConnections(resumed.promise);
      if (target.waiting === worker && worker.state === 'installed') worker.postMessage({type: 'atk-skip-waiting'});
    };
    worker.addEventListener('statechange', retryLater);
    retryLater();
  };
  target.addEventListener('updatefound', () => { if (target.installing) watch(target.installing); });
  for (const worker of [target.installing, target.waiting]) if (worker) watch(worker);
}

function request(method, data) {
  return api(route, {method, body: JSON.stringify(data)});
}

// 購読し直せば直りうる番号。鍵や購読の不一致は、サービスにより400・401・403のどれかになる。
// pyfltr: allow-comment(外部制約)
const RESUBSCRIBABLE = [400, 401, 403];
const resubscribe = '「閉じていても通知する」で購読し直してください。';

function deliveryFailure(state) {
  if (!state.subscribed) return `購読が失効し、この端末へ通知が届きません。${resubscribe}`;
  const {refused} = state;
  const reason = refused === null ? '送信の失敗' : `HTTP ${refused}`;
  return 'この端末へ通知が届きません。' + (canResubscribe(state)
    ? `${resubscribe}再発したら、AWIで調査を依頼してください（${reason}）。`
    : `購読し直しても直らないため、AWIで修正を依頼してください（${reason}）。`);
}

function canResubscribe({subscribed, refused}) {
  return !subscribed || refused === null || RESUBSCRIBABLE.includes(refused);
}

async function syncButtons(isCurrent = () => true) {
  const subscribe = byId('push-subscribe-button');
  const unsubscribe = byId('push-unsubscribe-button');
  const saved = await registration.pushManager.getSubscription();
  const state = saved && await request('POST', {endpoint: saved.endpoint, check: true});
  if (!isCurrent()) return '';
  subscription = saved;
  const failing = Boolean(state) && (!state.subscribed || 'refused' in state);
  subscribe.hidden = Boolean(state) && !(failing && canResubscribe(state)) || Notification.permission !== 'granted';
  // 許可を求める間は「通知を有効化」だけ、購読し直す間は購読だけを出す。2つ並べると、狭い画面で同期と新規追加が画面の外へ出る。
  // pyfltr: allow-comment(判断の理由)
  unsubscribe.hidden = !subscription || !subscribe.hidden;
  return failing && Notification.permission === 'granted' ? deliveryFailure(state) : '';
}

function checkDelivery({repeat = false} = {}) {
  checks = checks.catch(() => {}).then(async () => {
    let message;
    let started;
    do {
      started = changing;
      await started;
      message = await syncButtons(() => changing === started);
    } while (changing !== started);
    const changed = message !== failure;
    failure = message;
    if (changed || repeat) showFailure();
    return message;
  });
  return checks;
}

function showFailure() {
  if (failure) reportFailure(failure, {key: 'push-delivery', place: 'page', lasting: true});
  else resolveFailure('push-delivery');
}

export function initializePush() {
  pushInitialization ??= setup().catch(error => {
    if (readFailure(error.status) === 'temporary') {
      if (publicKey) return;
      pushInitialization = undefined;
      // 通信できない時は、画面の帯が失敗を示している。次に確かめる時にやり直す。 pyfltr: allow-comment(判断の理由)
      if (!setupRetried) {
        setupRetried = true;
        return;
      }
    }
    setGlobalError('Web Pushを準備できませんでした。' + subscriptionRetry, 'push-setup');
  });
}

async function setup() {
  const subscribe = byId('push-subscribe-button');
  const unsubscribe = byId('push-unsubscribe-button');
  if (LEAVING_TRANSPORT || !window.isSecureContext || !('serviceWorker' in navigator)) return;
  if (!registration && !await prepareWorker()) return;
  if (!subscribe || !unsubscribe || !('Notification' in window) || !('PushManager' in window)) return;
  publicKey = (await api(route)).public_key;
  resolveFailure('push-setup');
  subscribe.addEventListener('click', () => { startChange(false); });
  unsubscribe.addEventListener('click', () => { startChange(true); });
  await checkDelivery();
}

async function prepareWorker() {
  if (ENCRYPTED_TRANSPORT) {
    registration = await navigator.serviceWorker.ready;
    navigator.serviceWorker.addEventListener('controllerchange', async () => {
      const current = await navigator.serviceWorker.ready;
      if (current === registration) return;
      registration = current;
      replaceOldWorker(current);
    });
  } else {
    const current = await navigator.serviceWorker.getRegistration();
    if (isTransportWorker(current?.active)) {
      if (await current.unregister()) location.reload();
      return false;
    }
    const installed = await navigator.serviceWorker.register(`${BASE_PATH}/wi-push-worker.js`);
    const ready = await navigator.serviceWorker.ready;
    if (ready.scope !== installed.scope) return false;
    registration = ready;
  }
  replaceOldWorker(registration);
  return true;
}

async function discardSubscription() {
  if (!subscription) return;
  await request('DELETE', {endpoint: subscription.endpoint});
  await subscription.unsubscribe();
}

function startChange(remove) {
  if (!busy) changing = changeSubscription(remove);
}

async function changeSubscription(remove) {
  const buttons = [byId('push-subscribe-button'), byId('push-unsubscribe-button')];
  const pressed = buttons[remove ? 1 : 0];
  const pressedFocused = document.activeElement === pressed;
  busy = true;
  resolveFailure('push');
  buttons.forEach(button => { button.setAttribute('aria-disabled', 'true'); });
  setBusy(pressed, true);
  const replacing = !remove && Boolean(subscription);
  try {
    if (remove) {
      subscription = await registration.pushManager.getSubscription();
      await discardSubscription();
    } else {
      // 残っている購読を捨てずに購読すると、同じ宛先がそのまま返るか、鍵が違えば失敗する。
      // pyfltr: allow-comment(外部制約)
      await discardSubscription();
      const created = await registration.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: publicKey});
      await request('POST', created.toJSON());
      if (replacing) notifySuccess({key: 'push', message: 'この端末のWeb Pushを購読し直しました。'});
    }
  } catch (error) {
    if (error.outcomeUnknown) {
      setGlobalError(error.message, 'push', {pressed: true});
      return;
    }
    const failed = remove ? 'Web Pushの購読を解除できませんでした。' : 'Web Pushを購読できませんでした。';
    const next = !remove && (Notification.permission === 'denied' || error?.name === 'NotAllowedError')
      ? 'ブラウザーのこのサイトの通知設定で許可してから、もう一度購読してください。'
      : subscriptionRetry;
    reportFailure(failed + next, {key: 'push', place: 'page', pressed: true});
  } finally {
    try {
      if (!await syncButtons()) {
        failure = '';
        showFailure();
      }
    } catch {
      setGlobalError('Web Pushの購読状態を取得できませんでした。' + subscriptionRetry);
    }
    buttons.forEach(button => { setBusy(button, false); });
    busy = false;
    const counterpart = buttons[remove ? 0 : 1];
    if (pressedFocused && pressed.hidden && !counterpart.hidden && focusStayedOn(pressed)) counterpart.focus();
  }
}

async function pushHandlesNotifications() {
  try {
    const message = await checkDelivery({repeat: true});
    return Boolean(subscription) && !message;
  } catch {
    return false;
  }
}

// 画面が自分で出す通知は、再読み込みや終了で画面が消えるとクリックを受け取れず、ブラウザーがサイトの最上位を開く。
// pyfltr: allow-comment(外部制約)
export async function showPageNotifications(notices) {
  await pushInitialization;
  if (!registration) return;
  if (await pushHandlesNotifications()) withheld.push(...notices);
  else await displayNotifications(notices);
}

// 送信の結果が決まった時と、その知らせが届いていないことのある再接続の時に調べ直す。
// 新しいUWIを受け取った時の確認は、サーバーの送信より先に終わるため、最初の1件が断られたことはここで分かる。
// pyfltr: allow-comment(判断の理由)
export async function recheckPush() {
  const joined = pushInitialization;
  if (setupRetried) initializePush();
  await pushInitialization;
  // 先に始まっていた準備は、通信が戻る前に送った要求の失敗で終わることがある。 pyfltr: allow-comment(判断の理由)
  if (joined && !pushInitialization) {
    initializePush();
    await pushInitialization;
  }
  // 購読のないタブも調べる。別のタブが購読し直す途中で調べていると、購読がないと覚えたままになる。 pyfltr: allow-comment(判断の理由)
  if (!publicKey) return;
  let undelivered;
  try {
    // 保留した後に購読を解除すると、サーバーから届く宛先がなくなる。 pyfltr: allow-comment(判断の理由)
    undelivered = Boolean(await checkDelivery()) || !subscription;
  } catch {
    return;
  }
  const notices = withheld.splice(0);
  if (undelivered) await displayNotifications(notices);
}

async function displayNotifications(notices) {
  await Promise.all(notices.map(({title, filename, tag}) => registration.showNotification(title, {
    tag, body: filename, data: {url: './?' + new URLSearchParams({filename})}
  })));
}
