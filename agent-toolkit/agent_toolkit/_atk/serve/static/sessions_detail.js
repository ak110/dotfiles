import {decorateWiReferences} from "./wi_reference.js";
import {BASE_PATH, attachScrollEdges, beginOperation, isSelected, timedFetch, formatUsd} from "./common.js";
import {createCurrentRead, responseFailure} from "./current_read.js";
import {renderSessionEvent} from "./session_event.js";

export const MISSING_REASON = "削除されたか、移動先を特定できません。一覧から記録を選び直してください。";

export function createSessionDetail({ENGINE_LABELS, sessionDiagnostic, formatTime, getSessions, onSelect, onMove, onMissing}) {
  // サブエージェントの記録は左ペインの一覧に現れないため、委譲元の記録を古い順に保持して戻れるようにする。  // pyfltr: allow-comment
  let parentTrail = [];
  let renderLimit = 0;
  const DETAIL_PAGE_SIZE = 100;
  let currentDetail = null;
  // 記録の本文の応答は費用を含まず、別に取得する費用があることだけを示すか。  // pyfltr: allow-comment
  let costDeferred = false;
  let waitingForList = true;
  const FOLLOW_TAIL_PX = 48;
  // 描画済みの末尾からこの距離以内まで読み進めたら、続きのイベントを描画する。左ペインの番兵の`rootMargin`と同じ値とする。  // pyfltr: allow-comment
  const RENDER_AHEAD_PX = 400;

  let selected = null;
  let detailEl, detailTitleEl, detailUsageEl, recordMeta, recordFacts;
  function usageText(usage) {
    if (!usage) return "";
    const parts = [];
    for (const [key, label] of [["input_tokens", "入力"], ["output_tokens", "出力"]]) {
      const value = usage[key];
      if (Number.isFinite(value)) parts.push(`${label} ${value.toLocaleString()}`);
    }
    return parts.join(" · ");
  }

  function detailCost(detail) {
    const family = detail.cost;
    if (!family) return null;
    const listed = getSessions().find(item => isSelected({host: detail.host, engine: detail.engine, path: detail.path}, item));
    const own = parentTrail.length > 0 || Boolean(listed?.parent_path);
    const amount = own ? family.breakdown?.self : family;
    return amount && Number.isFinite(amount.known_usd) ? {amount, own, pricing: family.pricing} : null;
  }

  function costText(cost, pending = false) {
    if (!cost) return pending ? "推定費用: 算出中" : "";
    const amount = cost.amount;
    const unknown = amount.unknown_responses || 0;
    const models = Object.entries(amount.unknown_models || {})
      .map(([model, count]) => `${model || "モデル名なし"} ${count.toLocaleString()}件`).join("、");
    const unknownText = `単価不明 ${unknown.toLocaleString()}件${models ? `（${models}）` : ""}`;
    if (!amount.known_usd && (unknown || amount.incomplete)) {
      return unknown ? `推定費用: ${unknownText}` : "推定費用: 一部未算出";
    }
    const parts = [`推定${unknown || amount.incomplete ? "（既知分）" : ""} ${formatUsd(amount.known_usd)}`];
    if (unknown) parts.push(unknownText);
    if (amount.incomplete) parts.push("一部未算出");
    return parts.join(" · ");
  }

  function appendUnavailable(parent, label) {
    const span = document.createElement("span");
    span.className = "unavailable";
    span.textContent = label;
    parent.append(span);
  }

  function renderEvent(event, index, linkTarget, nested = false) {
    return renderSessionEvent(event, index, {
      formatTime, scope: detailEl, nested, linked: matchesLinkTarget(event, linkTarget),
      link: event.line != null && selected ? {href: eventUrl(event)} : null,
      renderResult: () => !conversationOnly && !nested && Number.isInteger(event.result_index) ?
        renderEvent(currentDetail.events[event.result_index], event.result_index, linkTarget, true) : null,
    });
  }

  function renderSubagents(detail, expanded) {
    const container = document.createElement("details");
    container.className = "subagents";
    container.open = Boolean(expanded);
    const heading = document.createElement("summary");
    heading.dataset.focusKey = "subagent-records";
    heading.textContent = `サブエージェント（${detail.subagents.length}件）`;
    container.append(heading);
    for (const subagent of detail.subagents) {
      const item = document.createElement("button");
      item.type = "button";
      item.className = "subagent-item ui-bar ui-row ui-indent";
      item.dataset.inset = "";
      if (subagent.path) item.dataset.focusKey = subagent.path;
      // 起動の深さを字下げで表す。`parent_agent_id`は深さ2以上の記録にしか現れないため使わない。  // pyfltr: allow-comment
      const depth = Number.isInteger(subagent.spawn_depth) ? subagent.spawn_depth : 0;
      item.dataset.depth = String(Math.max(0, depth - 1));
      const type = document.createElement("span");
      type.className = "subagent-type";
      type.textContent = subagent.agent_type || "(種別不明)";
      const description = document.createElement("span");
      description.className = "subagent-description";
      description.textContent = subagent.description || "";
      item.append(type, description);
      if (subagent.path) {
        item.addEventListener("click", () => openSession(detail.host, "claude", subagent.path, [...parentTrail, selected]));
      } else {
        item.disabled = true;
      }
      container.append(item);
      decorateWiReferences(description, {beforeLink: () => {
        const row = document.createElement("div");
        row.className = "subagent-reference-row";
        item.before(row);
        description.classList.add("ui-bar-tail");
        row.append(item, description);
        item.setAttribute("aria-label", [type.textContent, description.textContent].filter(Boolean).join(" "));
      }});
    }
    return container;
  }

  function renderBack() {
    const trail = parentTrail;
    const parent = trail[trail.length - 1];
    const button = document.createElement("button");
    button.type = "button";
    button.className = "detail-back button-secondary";
    button.dataset.focusKey = JSON.stringify([parent.host, parent.engine, parent.path]);
    button.textContent = "委譲元の記録へ戻る";
    button.addEventListener("click", () => openSession(parent.host, parent.engine, parent.path, trail.slice(0, -1)));
    return button;
  }

  // イベントは記録の先頭からの順で並び、追記で既存の位置は変わらないため、位置を識別に使う。  // pyfltr: allow-comment
  function captureDetailState() {
    const openStates = new Map();
    for (const block of detailEl.querySelectorAll("details[data-event-index]")) {
      openStates.set(block.dataset.eventIndex, block.open);
    }
    return {openStates, focus: captureDetailFocus(), renderLimit, scrollTop: detailEl.parentElement.scrollTop,
      subagentsOpen: detailEl.querySelector(".subagents")?.open};
  }

  function focusMatches(scope, target) {
    const {tag, key} = target;
    return [...scope.querySelectorAll(tag)].filter(node =>
      (node.dataset.focusKey ?? node.getAttribute("href")) === key &&
      (node.closest("[data-event-index]") ?? detailEl) === scope);
  }

  function captureDetailFocus() {
    const active = document.activeElement;
    if (!detailEl.contains(active)) return null;
    const scope = active.closest("[data-event-index]") ?? detailEl;
    const target = {
      event: scope.dataset.eventIndex,
      tag: active.localName,
      key: active.dataset.focusKey ?? active.getAttribute("href"),
    };
    return {...target, ordinal: focusMatches(scope, target).indexOf(active)};
  }

  function restoreDetailFocus(target) {
    if (!target) return;
    const scope = target.event === undefined ? detailEl :
      detailEl.querySelector(`[data-event-index="${CSS.escape(target.event)}"]`);
    if (!scope) return;
    focusMatches(scope, target)[target.ordinal]?.focus({preventScroll: true});
  }

  // ローカルの記録は本文の後に費用を別に取得するため、取得中は前回の値か「算出中」を表示する。  // pyfltr: allow-comment
  function renderCost(detail) {
    const cost = waitingForList ? null : detailCost(detail);
    const text = costText(cost, Boolean(detail.cost_pending || (waitingForList && detail.cost)));
    detailUsageEl.textContent = cost ? `${text}（${cost.own ? "この記録" : "子孫を含む"}）` : text;
    detailUsageEl.title = cost ? "API料金で換算した推定費用" : "";
  }

  // 推定費用は子孫の全記録を読むため、本文の表示を待たせないよう別のリクエストで取得する。  // pyfltr: allow-comment
  // 子孫の多い記録では算出に十数秒かかるため、算出中に記録が追記されても結果を捨てず、表示中の同じ記録へ反映する。  // pyfltr: allow-comment
  const costRead = createCurrentRead({
    screen: "sessions", key: "cost", message: "費用を取得できません。",
    read: async ({host, engine, path}, {signal}) => {
      const response = await timedFetch(
        "sessions", `${BASE_PATH}/api/sessions/cost?${new URLSearchParams({host, engine, path}).toString()}`, {fresh: true, signal}
      );
      if (!response.ok) throw responseFailure(response);
      return (await response.json()).cost;
    },
    show: cost => {
      if (cost && currentDetail) currentDetail.cost = cost;
      return false;
    },
    refuse: () => {},
    onBusy: ({reading}) => {
      if (!currentDetail) return;
      currentDetail.cost_pending = reading;
      renderCost(currentDetail);
    },
  });

  function loadDeferredCost() {
    if (!costDeferred) return;
    if (isSelected(costRead.target, selected)) void costRead.refresh();
    else void costRead.open({...selected});
  }

  let conversationOnly = true;
  let visibleEvents = [];
  let searchMatches = [];
  let searchPosition = -1;
  let updateScrollEdges = () => {};
  function eventUrl(event, inConversation = conversationOnly) {
    const url = new URL(BASE_PATH + "/sessions", location.href);
    url.search = new URLSearchParams({
      ...selected, ...(inConversation ? {} : {view: "all"}),
      line: String(event.line), ordinal: String(event.ordinal),
    });
    return url.href;
  }
  function linkTargetFromUrl() {
    if (!location.pathname.endsWith("/sessions")) return null;
    const params = new URLSearchParams(location.search);
    const [host, engine, path] = ["host", "engine", "path"].map(key => params.get(key));
    if (!params.has("line") || !isSelected(selected, {host, engine, path})) return null;
    return {line: Number(params.get("line")), ordinal: params.has("ordinal") ? Number(params.get("ordinal")) : null};
  }
  function matchesLinkTarget(event, target) {
    return target && event.line === target.line && (target.ordinal === null || event.ordinal === target.ordinal);
  }
  function detailEvents(detail) {
    // pyfltr: allow-comment 会話だけの表示は発話・依頼・報告を出し、ツール実行のまとめ（rank 3）は出さない。
    if (conversationOnly) return (detail.conversation ?? []).flatMap(row => {
      const source = detail.events[row.index];
      if (!source || row.rank === 3) return [];
      const event = {...source, text: row.text};
      if (row.rank === 1) {
        const request = source.kind === "user" || source.kind === "injected";
        if (!request && !row.text) return [];
        event.conversationLabel = request ? "委譲元からの依頼" : "委譲先の最終発話";
      }
      return [{index: row.index, event}];
    });
    return detail.events.flatMap((event, index) => event.report_index == null ? [{event, index}] : []);
  }
  function appendEvents(end, preserved) {
    const linkTarget = linkTargetFromUrl();
    for (const {event, index} of visibleEvents.slice(renderLimit, end)) {
      const block = renderEvent(event, index, linkTarget);
      const open = preserved?.openStates.get(String(index));
      if (open !== undefined) block.open = open;
      const nested = block.querySelector("details[data-event-index]");
      if (nested) nested.open = preserved?.openStates.get(nested.dataset.eventIndex) ?? nested.open;
      detailEl.append(block);
    }
    // 描画を要求した範囲を保ち、次の追記もこの範囲内ならスクロールせず表示する。  // pyfltr: allow-comment
    renderLimit = Math.max(renderLimit, end);
    updateScrollEdges();
  }
  // pyfltr: allow-comment 読んでいる発話の判定は、scrollToEventの着地位置（帯の下端から発話のscroll-marginだけ離した位置）を基準にする。
  function currentPosition() {
    const blocks = [...detailEl.querySelectorAll(":scope > [data-event-index]")];
    if (!blocks.length) return 0;
    const scroller = detailScroller();
    const scrollerTop = scroller.getBoundingClientRect().top + scroller.clientTop;
    const toolbarBottom = document.getElementById("session-reading").getBoundingClientRect().bottom;
    const landingMargin = Number.parseFloat(getComputedStyle(blocks[0]).scrollMarginBlockStart);
    const top = Math.ceil(Math.max(toolbarBottom, scrollerTop) + landingMargin);
    // pyfltr: allow-comment 発話は間隔を空けずに並ぶため、移動先の直前の発話の下端は着地位置と小数点以下でずれうる。1px以内のずれは着地位置より上として扱う。
    return blocks.find(block => block.getBoundingClientRect().bottom > top + 1)?.dataset.eventIndex ?? 0;
  }
  function moveToEvent(index) {
    const position = visibleEvents.findIndex(item => item.index === index ||
      (!conversationOnly && item.event.result_index === index));
    if (position < 0) return null;
    if (position >= renderLimit) appendEvents(position + 1);
    const target = detailEl.querySelector(`[data-event-index="${index}"]`);
    if (!target) return null;
    for (let node = target; node && node !== detailEl; node = node.parentElement) {
      if (node.tagName === "DETAILS") node.open = true;
    }
    scrollToEvent(target);
    return target;
  }
  function moveToUrlEvent() {
    const linkTarget = linkTargetFromUrl();
    if (!linkTarget) return false;
    const matches = currentDetail.events.flatMap((event, index) => matchesLinkTarget(event, linkTarget) ? [index] : []);
    // pyfltr: allow-comment `view`の無い古いリンクは全件表示で作られたため、指す項目が会話だけの表示に無ければ全件表示で開く。
    const url = new URL(location.href);
    if (conversationOnly && !url.searchParams.has("view") && matches.length &&
        !visibleEvents.some(({index}) => matches.includes(index))) {
      conversationOnly = false;
      document.getElementById("session-conversation").checked = false;
      url.searchParams.set("view", "all");
      history.replaceState(history.state, "", url);
      renderDetail(currentDetail);
    }
    const target = matches.map(moveToEvent).filter(Boolean);
    if (target[0]) scrollToEvent(target[0]);
    return target.length > 0;
  }
  function currentSearch() { return document.getElementById("session-search").value.trim(); }
  function refreshSearch(move = false, previousMatch = null) {
    const needle = currentSearch().toLowerCase();
    const inputs = conversationOnly ? visibleEvents : (currentDetail?.events ?? []).map((event, index) => ({event, index}));
    searchMatches = needle ? inputs.flatMap(({event, index}) => {
      const value = [event.text, event.name, JSON.stringify(event.detail ?? "")].filter(Boolean).join("\n").toLowerCase();
      return value.includes(needle) ? [index] : [];
    }) : [];
    searchPosition = searchMatches.length ? Math.max(0, searchMatches.indexOf(previousMatch)) : -1;
    showSearch(move);
  }
  function showSearch(move) {
    const count = document.getElementById("session-search-count");
    count.textContent = currentSearch() ? `${searchPosition + 1} / ${searchMatches.length}件` : "";
    for (const id of ["session-search-prev", "session-search-next"]) document.getElementById(id).disabled = !searchMatches.length;
    CSS.highlights?.delete("session-search");
    detailEl.querySelector(".event-search-match")?.classList.remove("event-search-match");
    if (searchPosition < 0) return;
    const index = searchMatches[searchPosition];
    const target = move ? moveToEvent(index) : detailEl.querySelector(`[data-event-index="${index}"]`);
    if (!target) return;
    target.classList.add("event-search-match");
    if (!CSS.highlights || typeof Highlight === "undefined") return;
    const query = currentSearch().toLowerCase();
    const walker = document.createTreeWalker(target, NodeFilter.SHOW_TEXT);
    const ranges = [];
    while (walker.nextNode()) {
      const node = walker.currentNode;
      const value = node.textContent.toLowerCase();
      for (let start = value.indexOf(query); start >= 0; start = value.indexOf(query, start + query.length)) {
        if (start + query.length > node.length) continue;
        const range = new Range();
        range.setStart(node, start);
        range.setEnd(node, start + query.length);
        ranges.push(range);
      }
    }
    CSS.highlights.set("session-search", new Highlight(...ranges));
  }
  function moveUser(delta) {
    const current = Number(currentPosition());
    const candidates = visibleEvents.filter(({event, index}) => event.user_navigation && (index - current) * delta > 0);
    const target = delta === 1 ? candidates[0] : candidates.at(-1);
    if (target) moveToEvent(target.index);
  }
  function setConversation(checked) {
    if (!currentDetail) return;
    const current = Number(currentPosition());
    conversationOnly = checked;
    const url = new URL(location.href);
    if (checked) url.searchParams.delete("view");
    else url.searchParams.set("view", "all");
    url.searchParams.delete("line");
    url.searchParams.delete("ordinal");
    history.replaceState(history.state, "", url);
    renderDetail(currentDetail);
    const anchor = visibleEvents.findLast(({index}) => index <= current);
    if (anchor) moveToEvent(anchor.index);
  }

  // pyfltr: allow-comment 一覧と並べて表示する幅では一覧の行と重なるため、CSSで詳細だけを表示する狭い幅に限って示す。
  function setOrigin(host, startedAt) {
    document.getElementById("session-origin").textContent =
      [host, startedAt ? `開始 ${formatTime(startedAt)}` : ""].filter(Boolean).join(" · ");
  }

  // 一覧が遅くても本文は先に表示し、親子関係が分かってから費用の範囲と見出しを更新する。  // pyfltr: allow-comment
  function initialListReady() {
    waitingForList = false;
    if (currentDetail) renderHeading(currentDetail);
  }

  function renderHeading(detail) {
    const engineLabel = ENGINE_LABELS[detail.engine] || detail.engine;
    const entry = getSessions().find(item => isSelected(selected, item));
    detailTitleEl.textContent = detail.session_name || entry?.label || engineLabel;
    setOrigin(detail.host, detail.started_at);
    document.getElementById("session-context").textContent =
      [detail.session_name || entry?.label ? engineLabel : "", detail.cwd || entry?.cwd].filter(Boolean).join(" · ");
    renderCost(detail);
  }

  function renderDetail(detail, preserved = null) {
    currentDetail = detail;
    renderHeading(detail);
    detailEl.replaceChildren();

    if (parentTrail.length > 0) {
      detailEl.append(renderBack());
    }

    recordFacts.replaceChildren();
    if (usageText(detail.usage)) {
      recordFacts.textContent = `${detail.omitted_bytes ? "表示範囲の" : ""}トークン ${usageText(detail.usage)}`;
    }

    if (Array.isArray(detail.subagents) && detail.subagents.length > 0) {
      detailEl.append(renderSubagents(detail, preserved?.subagentsOpen));
    } else if (detail.subagents_unavailable) {
      // サブエージェントが無い場合は何も表示しないため、有無を判定できなかったことは明示して区別する。  // pyfltr: allow-comment
      const note = document.createElement("div");
      note.className = "secondary-text";
      appendUnavailable(note, sessionDiagnostic(detail, "サブエージェントの一覧を取得できません（リモートホストのdotfilesを更新すると表示されます）"));
      detailEl.append(note);
    }

    if (detail.broken_lines > 0) {
      const broken = document.createElement("p");
      broken.className = "session-warning secondary-text";
      broken.textContent = `解析できない行が${detail.broken_lines}件あります`;
      detailEl.append(broken);
    }

    if (detail.omitted_bytes > 0) {
      const omitted = document.createElement("p");
      omitted.className = "session-omitted secondary-text";
      omitted.textContent = "これより前の記録は省略しています";
      detailEl.append(omitted);
    }

    visibleEvents = detailEvents(detail);
    renderLimit = 0;
    if (!visibleEvents.length) {
      const empty = document.createElement("p");
      empty.className = "empty-state";
      empty.textContent = conversationOnly ? "表示できる会話はありません。" : "表示できる発話や操作はありません。";
      detailEl.append(empty);
    }
    setReadingControlsVisible(true);
    appendEvents(preserved ? preserved.renderLimit : DETAIL_PAGE_SIZE, preserved);
    restoreDetailFocus(preserved?.focus);
    refreshSearch(false, preserved ? searchMatches[searchPosition] : null);
    detailScroller().scrollTop = preserved ? preserved.scrollTop : 0;
    renderEventsNearEnd();
  }

  // 短い記録でスクロールが生じない場合も、末尾が近い限り続けて記録の最後まで描画する。  // pyfltr: allow-comment
  // 追加の描画ではスクロール位置を動かさず、エンドユーザーが読んでいる位置を保つ。  // pyfltr: allow-comment
  function renderEventsNearEnd() {
    if (!currentDetail) return;
    const scroller = detailScroller();
    while (
      renderLimit < visibleEvents.length
      && scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= RENDER_AHEAD_PX
    ) {
      appendEvents(renderLimit + DETAIL_PAGE_SIZE);
    }
  }
  function detailScroller() {
    return detailEl.parentElement;
  }
  // pyfltr: allow-comment 読む操作の帯は本文の上端に留まるため、発話の先頭を帯の下（発話のscroll-marginの分だけ離した位置）へ送る。
  function scrollToEvent(target) {
    const scroller = detailScroller();
    const toolbar = document.getElementById("session-reading");
    const covered = toolbar.hidden ? 0 : toolbar.offsetHeight;
    const margin = parseFloat(getComputedStyle(target).scrollMarginBlockStart) || 0;
    scroller.scrollTop += target.getBoundingClientRect().top - scroller.getBoundingClientRect().top - covered - margin;
  }

  function isReadingTail() {
    if (!currentDetail || renderLimit < visibleEvents.length) return false;
    const scroller = detailScroller();
    return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= FOLLOW_TAIL_PX;
  }

  function refuseDetail(error, {first, failure}) {
    // 開いた後に見つからなくなった場合は、失敗の表示を`onMissing`へ任せる。  // pyfltr: allow-comment
    if (failure === "missing" && !first) {
      onMissing(selected);
      return;
    }
    costRead.leave();
    currentDetail = null;
    setReadingControlsVisible(false);
    detailEl.replaceChildren();
    const alert = document.createElement("p");
    alert.setAttribute("role", "status");
    const message = failure === "missing" ? `記録が見つかりません。${MISSING_REASON}` :
      failure === "unknown" ? "記録を読む処理に不具合があり、表示できません。「atk serve」のログに原因が残っています。" :
      error.status === 403 ? "アクセスが拒否されました。接続先の認証または読み取り権限を確認してください。" :
      "記録を取得できません。";
    alert.textContent = `${message} ${sessionDiagnostic(selected, "")}`;
    detailEl.append(alert);
  }

  // Codexはthreadのアーカイブと解除で記録を別の保存先へ移す。選択中の記録が移ったら、選択とURLを移動先へ合わせる。  // pyfltr: allow-comment
  function followPath(path) {
    if (!selected || selected.path === path) return;
    selected = {...selected, path};
    if (location.pathname.endsWith("/sessions") && location.search) {
      const url = new URL(location.href);
      url.searchParams.set("path", path);
      history.replaceState(history.state, "", url);
    }
    onMove(selected);
  }

  const detailRead = createCurrentRead({
    screen: "sessions", key: "detail", message: "セッションの詳細を取得できません。",
    // 記録の移動に追従するため、開いた時の場所でなく選択中の場所を読む。  // pyfltr: allow-comment
    read: async (_target, {signal, options}) => {
      const response = await timedFetch(
        "sessions", `${BASE_PATH}/api/sessions/detail?${new URLSearchParams(selected).toString()}`, {fresh: true, signal}, options.timing
      );
      if (!response.ok) throw responseFailure(response);
      return response.text();
    },
    identity: text => text,
    show: showDetail,
    // 一覧から決まる見出しと、子孫の記録で変わる費用は、記録の本文が同じでも変わる。  // pyfltr: allow-comment
    unchanged: () => {
      renderHeading(currentDetail);
      loadDeferredCost();
    },
    refuse: refuseDetail,
    beforeNotice: () => { detailEl.querySelector(":scope > .inline-loading")?.remove(); },
    scroller: () => detailScroller(),
  });

  // 末尾を読んでいた場合は追記の末尾へ追従し、それ以外は位置を保つ。末尾より上を読んでいる間に届いた追記は、  // pyfltr: allow-comment
  // エンドユーザーが末尾まで読み進めた時点で`renderEventsNearEnd`が描画する。  // pyfltr: allow-comment
  function showDetail(text, context) {
    const detail = JSON.parse(text);
    followPath(detail.path);
    costDeferred = Boolean(detail.cost_pending);
    if (!currentDetail) {
      renderDetail(detail);
      context.positioned = moveToUrlEvent();
      loadDeferredCost();
      return;
    }
    const added = detail.events.length > currentDetail.events.length;
    const readingTail = isReadingTail();
    // 追記のたびに見出しが「算出中」へ戻らないよう、新しい費用が届くまで前回の値を表示する。  // pyfltr: allow-comment
    if (detail.cost_pending && currentDetail.cost && currentDetail.path === detail.path && currentDetail.host === detail.host) {
      detail.cost = currentDetail.cost;
    }
    renderDetail(detail, {...captureDetailState(), renderLimit: readingTail ? detail.events.length : renderLimit});
    loadDeferredCost();
    if (readingTail && added) {
      const scroller = detailScroller();
      scroller.scrollTop = scroller.scrollHeight;
      context.positioned = true;
    }
  }

  // `trail`は開こうとする記録の委譲元を古い順に並べる。左ペインから選んだ記録には委譲元が無いため、省略した場合は空とする。  // pyfltr: allow-comment
  async function openSession(host, engine, path, trail = [], updateUrl = true, focusDetail = true) {
    // ブラウザーの同じホストへの同時接続数は限られ（HTTP/1.1で6本、うち3本はSSEが使う）、  // pyfltr: allow-comment
    // 別の記録の算出の長いリクエストを残すと、次の詳細の取得が接続の空きを待つ。  // pyfltr: allow-comment
    if (!isSelected(costRead.target, {host, engine, path})) costRead.leave();
    selected = { host, engine, path };
    if (updateUrl && location.pathname.endsWith("/sessions")) {
      const url = new URL(location.href);
      url.search = new URLSearchParams({host, engine, path}).toString();
      history.pushState({atkSession: true}, "", url);
    }
    parentTrail = trail;
    currentDetail = null;
    conversationOnly = new URLSearchParams(location.search).get("view") !== "all";
    document.getElementById("session-conversation").checked = conversationOnly;
    recordFacts.replaceChildren();
    setReadingControlsVisible(false, {reserve: true});
    onSelect(selected);
    detailEl.replaceChildren();
    const entry = getSessions().find(item => isSelected(selected, item));
    detailTitleEl.textContent = entry?.label || ENGINE_LABELS[engine] || engine;
    setOrigin(host, entry?.started_at);
    document.getElementById("session-context").textContent = entry?.cwd ?? "";
    detailUsageEl.textContent = "";
    detailScroller().scrollTop = 0;
    if (focusDetail && matchMedia("(width <= 48rem)").matches) detailTitleEl.focus();
    const pendingStatus = document.createElement("div");
    pendingStatus.className = "inline-loading";
    pendingStatus.setAttribute("role", "progressbar");
    pendingStatus.setAttribute("aria-label", "記録を読み込み中");
    detailEl.append(pendingStatus);
    const operation = beginOperation("sessions", "open-session", {trigger: "click"});
    operation.end((await detailRead.open({host, engine, path}, {timing: operation.timing})).outcome);
  }
  // pyfltr: allow-comment 読み込み中は記録の情報と読む操作の行の場所を残し、読み込みの前後で本文の始まりを動かさない。
  function setReadingControlsVisible(visible, {reserve = false} = {}) {
    const toolbar = document.getElementById("session-reading");
    toolbar.hidden = !visible && !reserve;
    toolbar.inert = reserve;
    recordMeta.hidden = !visible && !reserve;
  }
  function init() {
    detailEl = document.getElementById("detail");
    detailTitleEl = document.getElementById("detail-title");
    detailUsageEl = document.getElementById("detail-usage");
    recordMeta = document.getElementById("session-record-meta");
    recordFacts = document.getElementById("session-record-facts");
    const controls = document.getElementById("session-reading");
    updateScrollEdges = attachScrollEdges(detailScroller(), controls.querySelector(".reading-options"), detailEl, {
      icons: true,
      beforeEnd: () => appendEvents(visibleEvents.length),
      hasMore: () => renderLimit < visibleEvents.length,
    });
    document.getElementById("session-conversation").addEventListener("change", event => setConversation(event.target.checked));
    document.getElementById("session-search").addEventListener("input", () => refreshSearch(true));
    for (const [name, delta] of [["prev", -1], ["next", 1]]) {
      document.getElementById(`session-user-${name}`).addEventListener("click", () => moveUser(delta));
      document.getElementById(`session-search-${name}`).addEventListener("click", () => {
        if (!searchMatches.length) return;
        searchPosition = (searchPosition + delta + searchMatches.length) % searchMatches.length;
        showSearch(true);
      });
    }
    detailScroller().addEventListener("scroll", renderEventsNearEnd, {passive: true});
  }
  function clear() {
    detailRead.leave();
    costRead.leave();
    selected = currentDetail = null;
    parentTrail = [];
    detailTitleEl.textContent = "セッションを選ぶ";
    detailUsageEl.textContent = "";
    setOrigin("", "");
    document.getElementById("session-context").textContent = "";
    detailEl.replaceChildren();
    setReadingControlsVisible(false);
  }
  return {init, clear, initialListReady, openSession, isChild: () => parentTrail.length > 0,
    refreshSelectedDetail: timing => detailRead.refresh({timing}),
    // 一覧が示した移動先へ合わせる。移動する前の場所を読んでいる応答は使わない。  // pyfltr: allow-comment
    followPath: path => {
      if (selected && selected.path !== path) detailRead.outdate();
      followPath(path);
    }};
}
