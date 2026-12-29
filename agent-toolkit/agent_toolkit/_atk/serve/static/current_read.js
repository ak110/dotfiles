import {readFailure, recordUpdateSuccess, setDisplayedReadError, setUpdateError, showKeptLoading} from "./common.js";

export function responseFailure(response, message = `HTTP ${response.status}`) {
  return Object.assign(new Error(message), {status: response.status, kind: response.headers.get("X-Atk-Read-Failure")});
}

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
        scroller.addEventListener("scroll", () => {
          if (scroller.scrollTop !== reading.shown) reading = {position: scroller.scrollTop, shown: scroller.scrollTop};
        }, {passive: true});
      }
      reading = {position: scroller.scrollTop, shown: scroller.scrollTop};
    },
    move(position) {
      scroller.scrollTop = position;
      const shown = scroller.scrollTop;
      // 隠れている間は位置を置けない。覚えたままにすると、開いて先頭から読み始めた後の更新で位置が変わる。
      // pyfltr: allow-comment(判断の理由)
      reading = {position: scroller.getClientRects().length > 0 ? position : shown, shown};
    },
  };
}

export function createCurrentRead(spec) {
  const {screen, key, message} = spec;
  const SUPERSEDED = {outcome: "superseded"};
  const newVisit = target => ({target, opening: true, first: true, identity: undefined});
  const position = spec.scroller && createReadingPosition(spec.scroller);
  let visit = Object.hasOwn(spec, "target") ? newVisit(spec.target) : null;
  let used = false;
  let received = false;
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
    clearKeptMark();
    visit = next;
    const previous = running;
    const waiting = queued;
    running = drawing = queued = null;
    previous?.controller.abort();
    waiting?.resolve(SUPERSEDED);
    if (key) setUpdateError(screen, key);
    position?.reset();
  }

  function clearKeptMark() {
    visit?.keptMark?.remove();
    if (visit) visit.keptMark = null;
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
      replacesKept: mine.showsKept ?? false,
      isCurrent: () => visit === mine && drawing === request,
    };
    let value;
    let failure = null;
    let released = false;
    const reading = (async () => spec.read(mine.target, context))().then(result => { value = result; }, error => { failure = {error}; });
    if (spec.kept && !received && request.first) await showKept(request, context);
    await reading;
    // サーバーがまだ読み終えていない応答は、成功とも失敗とも扱わず、前の表示と失敗の知らせを残す。
    // pyfltr: allow-comment(判断の理由)
    const unread = !failure && Boolean(spec.notYetRead?.(value));
    received ||= !failure && !unread;
    if (visit !== mine) return SUPERSEDED;
    if (request.outdated) return release(request);
    if (!opening && spec.paused?.()) {
      pending = true;
      release(request);
      return SUPERSEDED;
    }
    if (unread) {
      release(request);
      return {outcome: "waiting"};
    }
    try {
      if (failure) throw failure.error;
      clearKeptMark();
      const problem = spec.problem?.(value);
      if (key && !problem) recordUpdateSuccess(screen, key);
      const identity = spec.identity?.(value);
      if (identity !== undefined && identity === mine.identity) {
        const followed = spec.unchanged?.(value, context);
        release(request);
        await followed;
        return {outcome: "ok"};
      }
      const kept = opening && !context.replacesKept ? undefined : position?.current();
      drawing = request;
      const drawn = spec.show(value, context);
      if (visit === mine) {
        mine.opening = false;
        if (drawn !== false) mine.identity = identity;
        if (kept !== undefined && !context.positioned) position.move(kept);
      }
      if (problem) throw problem;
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

  // 画面を開いた時だけ、前回の内容を応答より先に出す。 pyfltr: allow-comment(判断の理由)
  async function showKept(request, context) {
    const {visit: mine} = request;
    const keptContext = {...context, kept: true};
    try {
      const value = await spec.read(mine.target, keptContext);
      if (visit !== mine || running !== request) return;
      drawing = request;
      await spec.show(value, keptContext);
      mine.showsKept = context.replacesKept = true;
      if (spec.keptLoading && visit === mine) mine.keptMark = showKeptLoading(...spec.keptLoading());
    } catch {
      // 控えがないか、控えた時と画面のファイルが違って描けない。続く応答で描く。 pyfltr: allow-comment(判断の理由)
    } finally {
      if (drawing === request) drawing = null;
    }
  }

  function fail(mine, error, context) {
    const kind = spec.failureKind?.(error, context) ?? readFailure(error.status, error.kind);
    if (!spec.refuse && !key) {
      clearKeptMark();
      return;
    }
    if (key && (kind === "temporary" || !spec.refuse)) {
      clearKeptMark();
      const after = spec.beforeNotice?.(error, context);
      const text = typeof message === "function" ? message(error) : message;
      setDisplayedReadError(screen, key, text, () => refresh(), {
        shown: error.shown ?? (!mine.opening || Boolean(context.replacesKept)), check: error.check, hosts: error.hosts,
        settle: error.settle, parts: error.parts,
        manual: spec.retryManually, duringRetry: spec.retryManually,
      });
      after?.();
      return;
    }
    if (key) setUpdateError(screen, key);
    const kept = context.opening ? undefined : position?.current();
    drawing = null;
    mine.opening = false;
    mine.identity = undefined;
    // 知らせずにやり直す失敗では、前回の内容の印を残す。 pyfltr: allow-comment(判断の理由)
    if (spec.refuse(error, {...context, failure: kind}) !== false && visit === mine) clearKeptMark();
    if (visit === mine && kept !== undefined) position.move(kept);
  }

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
    open(target, options = {}) {
      change(newVisit(target));
      return start(options);
    },
    adopt(target) {
      change({...newVisit(target), opening: false});
      reportBusy();
    },
    leave() {
      change(null);
      pending = false;
      reportBusy();
    },
    outdate() {
      if (!running) return;
      running.outdated = true;
      void queue(running.options);
    },
    displayed(value) {
      if (visit) visit.identity = spec.identity(value);
    },
    moveTo(top) { position.move(top); },
    takePending() {
      const taken = pending;
      pending = false;
      return taken;
    },
    async settled() {
      while (running) await running.finished;
    },
    get visit() { return visit; },
    isCurrent: token => token !== null && token === visit,
    get target() { return visit?.target; },
    get used() { return used; },
    get reading() { return running !== null; },
    get pending() { return pending; },
  };
}
