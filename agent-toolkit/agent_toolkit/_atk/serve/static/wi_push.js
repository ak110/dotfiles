import {BASE_PATH, ENCRYPTED_TRANSPORT, LEAVING_TRANSPORT, isTransportWorker, setBusy} from "./common.js";
import {api, setGlobalError, showToast} from "./wi_feedback.js";
import {byId} from "./wi_state.js";

const route = '/api/web-push';
let registration;
let publicKey;
let subscription;
let pushInitialization;
let busy = false;
// 購読の変更と状態の確認の順番。確認は1件ずつ進め、変更と重なった確認はやり直す。 pyfltr: allow-comment
let changing;
let checks = Promise.resolve();
// 今、この端末へ届かない理由。届いていれば空。 pyfltr: allow-comment
let failure = '';
let failureShown = '';
let waitingNotice;
// Web Pushが届くと判断して、画面から出さなかった通知。送信の結果が決まるまで持つ。 pyfltr: allow-comment
let withheld = [];
const subscriptionRetry = 'WI画面を開き直し、購読状態を確認して再試行してください。';

function request(method, data) {
  return api(route, {method, body: JSON.stringify(data)});
}

// 購読し直せば直りうる番号。鍵や購読の不一致は、サービスにより400・401・403のどれかになる。 pyfltr: allow-comment
const RESUBSCRIBABLE = [400, 401, 403];
const resubscribe = '「閉じていても通知する」で購読し直してください。';

// 購読が残っているのに届かない理由と、次の操作。 pyfltr: allow-comment
function deliveryFailure(state) {
  if (!state.subscribed) return `購読が失効し、この端末へ通知が届きません。${resubscribe}`;
  const {refused} = state;
  const reason = refused === null ? 'Web Pushを送れず、' : `配信サービスがWeb Pushを断り（HTTP ${refused}）、`;
  return `${reason}この端末へ通知が届きません。` + (canResubscribe(state)
    ? `${resubscribe}再発したら、AWIで調査を依頼してください。`
    : '購読し直しても直らないため、AWIで修正を依頼してください。');
}

function canResubscribe({subscribed, refused}) {
  return !subscribed || refused === null || RESUBSCRIBABLE.includes(refused);
}

// 購読の状態を確かめてボタンへ反映し、届いていなければ画面で知らせる文を返す。 pyfltr: allow-comment
async function syncButtons(isCurrent = () => true) {
  const subscribe = byId('push-subscribe-button');
  const unsubscribe = byId('push-unsubscribe-button');
  const saved = await registration.pushManager.getSubscription();
  const state = saved && await request('POST', {endpoint: saved.endpoint, check: true});
  if (!isCurrent()) return '';
  subscription = saved;
  const failing = Boolean(state) && (!state.subscribed || 'refused' in state);
  subscribe.hidden = Boolean(state) && !(failing && canResubscribe(state)) || Notification.permission === 'denied';
  // 購読し直す間は解除を出さない。2つ並べると、狭い画面で同期と新規追加が画面の外へ出る。 pyfltr: allow-comment
  unsubscribe.hidden = !subscription || !subscribe.hidden;
  return failing && Notification.permission !== 'denied' ? deliveryFailure(state) : '';
}

// 届かない理由が変わった時に知らせる。同じ理由は、閉じた後の再接続などでは出し直さず、`repeat`の時だけ出す。 pyfltr: allow-comment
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

// 別の操作の通知が出ている間は、それを消さずに、閉じられるのを待つ。 pyfltr: allow-comment
function showFailure() {
  const notice = byId('operation-notice');
  const occupied = !notice.hidden && !('vacated' in notice.dataset) &&
    !(failureShown && byId('operation-notice-message').textContent.includes(failureShown));
  if (occupied && failure) {
    waitingNotice ??= new MutationObserver(showFailure);
    waitingNotice.observe(notice, {attributes: true, attributeFilter: ['hidden', 'data-vacated']});
    return;
  }
  waitingNotice?.disconnect();
  if (!failure) return;
  failureShown = failure;
  setGlobalError(failure);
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
  subscribe.addEventListener('click', () => { startChange(false); });
  unsubscribe.addEventListener('click', () => { startChange(true); });
  await checkDelivery();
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
  buttons.forEach(button => { button.setAttribute('aria-disabled', 'true'); });
  setBusy(pressed, true);
  const replacing = !remove && Boolean(subscription);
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
      // 出したままの「届いていません」を、結果の通知に替える。 pyfltr: allow-comment
      if (replacing) showToast('この端末のWeb Pushを購読し直しました。');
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
      if (!await syncButtons()) failure = '';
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
    const message = await checkDelivery({repeat: true});
    return Boolean(subscription) && !message;
  } catch {
    return false;
  }
}

// 画面が自分で出す通知は、再読み込みや終了で画面が消えるとクリックを受け取れず、ブラウザーがサイトの最上位を開く。 pyfltr: allow-comment
// Service Workerの登録から出し、画面が消えた後のクリックもWeb Pushと同じ処理で対象を開く。 pyfltr: allow-comment
export async function showPageNotifications(notices) {
  await pushInitialization;
  if (!registration) return;
  if (await pushHandlesNotifications()) withheld.push(...notices);
  else await displayNotifications(notices);
}

// 送信の結果が決まった時と、その知らせが届いていないことのある再接続の時に調べ直す。 pyfltr: allow-comment
// 新しいUWIを受け取った時の確認は、サーバーの送信より先に終わるため、最初の1件が断られたことはここで分かる。 pyfltr: allow-comment
export async function recheckPush() {
  await pushInitialization;
  if (!subscription) return;
  let failing;
  try {
    failing = await checkDelivery();
  } catch {
    return;
  }
  const notices = withheld.splice(0);
  if (failing) await displayNotifications(notices);
}

async function displayNotifications(notices) {
  await Promise.all(notices.map(({title, filename}) => registration.showNotification(title, {
    body: filename, data: {url: './?' + new URLSearchParams({filename})}
  })));
}
