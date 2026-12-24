// 1つの対象（計画の本文、WIの詳細、一覧、発話など）を読んで表示する共通の部品。 pyfltr: allow-comment
// 応答を使ってよいか、いつ読み直すか、失敗の表示をいつ消すか、読み位置をどう保つかは、この部品だけが決める。 pyfltr: allow-comment
// - 対象が替わった後に届いた応答は、表示にも失敗の表示にも使わない。 pyfltr: allow-comment
// - 読んでいる間に届いた読み直しの求めは、今の取得の後の1回にまとめる。 pyfltr: allow-comment
// - 応答を受け取れたら、内容によらず前の失敗の表示を消す。 pyfltr: allow-comment
// - 同じ内容は描き直さない。描き直す時は、置き換える直前の読み位置を保つ。 pyfltr: allow-comment
import {readFailure, recordUpdateSuccess, setDisplayedReadError, setUpdateError} from "./common.js";

// 読み取りの失敗の応答を、部品が一時的な失敗かを見分けられる例外にする。 pyfltr: allow-comment
export function responseFailure(response, message = `HTTP ${response.status}`) {
  return Object.assign(new Error(message), {status: response.status, kind: response.headers.get("X-Atk-Read-Failure")});
}

// 内容を差し替える間の読み位置。低い内容（失敗の表示など）では位置が切り詰められるため、 pyfltr: allow-comment
// その後に読者が動かしていなければ、次の内容で元の位置へ戻す。 pyfltr: allow-comment
function createReadingPosition(getScroller) {
  let scroller = null;
  let reading = {position: 0, shown: 0};
  function current() {
    return scroller.scrollTop === reading.shown ? reading.position : scroller.scrollTop;
  }
  return {
    current,
    reset() {
      if (!scroller) {
        scroller = getScroller();
        // 画面が動かした時の値は`shown`と一致する。一致しなければ読者が動かしたので、覚えた位置を捨てる。 pyfltr: allow-comment
        scroller.addEventListener("scroll", () => {
          if (scroller.scrollTop !== reading.shown) reading = {position: scroller.scrollTop, shown: scroller.scrollTop};
        }, {passive: true});
      }
      reading = {position: scroller.scrollTop, shown: scroller.scrollTop};
    },
    move(position) {
      scroller.scrollTop = position;
      const shown = scroller.scrollTop;
      // 隠れている間は位置を置けない。覚えたままにすると、開いて先頭から読み始めた後の更新で位置が変わる。 pyfltr: allow-comment
      reading = {position: scroller.getClientRects().length > 0 ? position : shown, shown};
    },
  };
}

// screen・key・message: 一時的な失敗の表示。`key`を省くと、失敗を全て`refuse`へ渡し、自動では読み直さない。 pyfltr: allow-comment
// target: 替わらない対象を読む時に渡す。省くと、`open`か`adopt`を呼ぶまで何も読まない。 pyfltr: allow-comment
// read(target, context): 内容を読んで返す。`context.signal`は対象が替わった時に中止を知らせる。 pyfltr: allow-comment
// identity(value): 同じ内容かを見分ける値。省くと、応答のたびに`show`を呼ぶ。 pyfltr: allow-comment
// show(value, context): 内容を表示する。図など後から続く描画の終わりは`Promise`で返し、続きは`context.isCurrent()`で確かめる。 pyfltr: allow-comment
//   内容を表示へ出さなかった時は`false`を返す。`context.opening`はこの対象の最初の表示、`context.first`は最初の取得。 pyfltr: allow-comment
//   読み位置を画面が決めた時は`context.positioned`を真にする。 pyfltr: allow-comment
// problem(value): 応答は受け取れたが、その中に取得の失敗がある時に、表示した後に知らせる例外を返す。 pyfltr: allow-comment
// unchanged(value, context): 同じ内容を受け取った時の、描き直さない処理。 pyfltr: allow-comment
// refuse(error, context): 待っても直らない失敗の表示。省くと、全ての失敗を一時的な失敗として扱う。 pyfltr: allow-comment
// beforeNotice(error, context): 一時的な失敗を表示する直前の処理。返した関数は、表示した直後に呼ぶ。 pyfltr: allow-comment
// failureKind(error): 失敗の種類。省くと、応答の状態コードから決める。 pyfltr: allow-comment
// paused(): 真の間は、表示した後の読み直しを表示に使わずに控える（`takePending`で受け取る）。 pyfltr: allow-comment
// scroller(): 読み位置を保つ要素。省くと位置を扱わない。 pyfltr: allow-comment
// onBusy({reading, opening, options, queued}): 取得の開始と終わりと、読み直しを控えた時に呼ぶ。 pyfltr: allow-comment
// retryManually: 失敗の表示の「再取得」の処理。省くと、自動の再試行と同じく読み直す。 pyfltr: allow-comment
export function createCurrentRead(spec) {
  const {screen, key, message} = spec;
  const SUPERSEDED = {outcome: "superseded"};
  const newVisit = target => ({target, opening: true, first: true, identity: undefined});
  const position = spec.scroller && createReadingPosition(spec.scroller);
  let visit = Object.hasOwn(spec, "target") ? newVisit(spec.target) : null;
  let used = false;
  let running = null;
  let drawing = null;
  let queued = null;
  let pending = false;

  function reportBusy() {
    spec.onBusy?.({
      reading: running !== null || drawing !== null, opening: running?.opening ?? false,
      options: running?.options ?? null, queued: queued?.options ?? null,
    });
  }

  function change(next) {
    used = true;
    visit = next;
    const previous = running;
    const waiting = queued;
    running = drawing = queued = null;
    previous?.controller.abort();
    waiting?.resolve(SUPERSEDED);
    if (key) setUpdateError(screen, key);
    position?.reset();
  }

  function start(options) {
    const request = {visit, options, opening: visit.opening, first: visit.first, outdated: false, controller: new AbortController()};
    running = request;
    visit.first = false;
    pending = false;
    reportBusy();
    request.finished = perform(request);
    return request.finished;
  }

  // 取得を終え、控えた求めがあれば1回だけ読み直す。その完了を返す。 pyfltr: allow-comment
  function release(request) {
    if (running !== request) return undefined;
    const waiting = queued;
    running = queued = null;
    reportBusy();
    if (waiting) void refresh(waiting.options).then(waiting.resolve);
    return waiting?.promise;
  }

  function queue(options) {
    queued ??= {options: {}, ...Promise.withResolvers()};
    Object.assign(queued.options, options);
    reportBusy();
    return queued.promise;
  }

  async function perform(request) {
    const {visit: mine, options, opening} = request;
    const context = {
      options, opening, first: request.first, signal: request.controller.signal, positioned: false,
      isCurrent: () => visit === mine && drawing === request,
    };
    let value;
    let failure = null;
    let released = false;
    try {
      value = await spec.read(mine.target, context);
    } catch (error) {
      failure = {error};
    }
    if (visit !== mine) return SUPERSEDED;
    if (request.outdated) return release(request);
    if (!opening && spec.paused?.()) {
      pending = true;
      release(request);
      return SUPERSEDED;
    }
    try {
      if (failure) throw failure.error;
      const problem = spec.problem?.(value);
      if (key && !problem) recordUpdateSuccess(screen, key);
      const identity = spec.identity?.(value);
      if (identity !== undefined && identity === mine.identity) {
        const followed = spec.unchanged?.(value, context);
        release(request);
        await followed;
        return {outcome: "ok"};
      }
      const kept = opening ? undefined : position?.current();
      drawing = request;
      const drawn = spec.show(value, context);
      if (visit === mine) {
        mine.opening = false;
        if (drawn !== false) mine.identity = identity;
        if (kept !== undefined && !context.positioned) position.move(kept);
      }
      if (problem) throw problem;
      // 続く描画（外部から読み込む図など）を待つ間も、次の読み直しを始められるようにする。 pyfltr: allow-comment
      release(request);
      released = true;
      await drawn;
      return context.isCurrent() ? {outcome: "ok"} : SUPERSEDED;
    } catch (error) {
      if (visit !== mine || (released && drawing !== request)) return SUPERSEDED;
      fail(mine, error, context);
      release(request);
      return {outcome: "error", error};
    } finally {
      if (drawing === request) {
        drawing = null;
        reportBusy();
      }
    }
  }

  function fail(mine, error, context) {
    const kind = spec.failureKind?.(error, context) ?? readFailure(error.status, error.kind);
    if (!spec.refuse && !key) return;
    if (key && (kind === "temporary" || !spec.refuse)) {
      const after = spec.beforeNotice?.(error, context);
      const text = typeof message === "function" ? message(error) : message;
      setDisplayedReadError(screen, key, text, () => refresh(), spec.retryManually);
      after?.();
      return;
    }
    if (key) setUpdateError(screen, key);
    const kept = context.opening ? undefined : position?.current();
    drawing = null;
    mine.opening = false;
    mine.identity = undefined;
    spec.refuse(error, {...context, failure: kind});
    if (visit === mine && kept !== undefined) position.move(kept);
  }

  // 今の対象を読み直す。`options`は`read`と`show`へ渡し、控えた求めの分は後から届いた値で上書きする。 pyfltr: allow-comment
  function refresh(options = {}) {
    if (!visit) return Promise.resolve(SUPERSEDED);
    if (running) return queue(options);
    if (!visit.opening && spec.paused?.()) {
      pending = true;
      return Promise.resolve(SUPERSEDED);
    }
    return start(options);
  }

  return {
    refresh,
    // 対象を替えて読む。同じ対象でも、開き直しとして前の応答と失敗を捨てる。 pyfltr: allow-comment
    open(target, options = {}) {
      change(newVisit(target));
      return start(options);
    },
    // 画面が既に内容を表示した対象へ替える。`identity`と比べる値は`displayed`で伝える。 pyfltr: allow-comment
    adopt(target) {
      change({...newVisit(target), opening: false});
      reportBusy();
    },
    leave() {
      change(null);
      pending = false;
      reportBusy();
    },
    // 進行中の取得より新しい変更を画面が表示したか、保存した。始めた後の変更を含まない応答は、使わずに読み直す。 pyfltr: allow-comment
    outdate() {
      if (!running) return;
      running.outdated = true;
      void queue(running.options);
    },
    // 読み取りによらず、画面が表示した内容を伝える。 pyfltr: allow-comment
    displayed(value) {
      if (visit) visit.identity = spec.identity(value);
    },
    moveTo(top) { position.move(top); },
    takePending() {
      const taken = pending;
      pending = false;
      return taken;
    },
    // 進行中の取得の終わり。 pyfltr: allow-comment
    settled: () => running?.finished ?? Promise.resolve(),
    // 今の対象の印。操作の応答を、送った時と同じ対象に出してよいかを`isCurrent`で確かめる。 pyfltr: allow-comment
    get visit() { return visit; },
    isCurrent: token => token !== null && token === visit,
    get target() { return visit?.target; },
    get used() { return used; },
    get reading() { return running !== null; },
    get pending() { return pending; },
  };
}
