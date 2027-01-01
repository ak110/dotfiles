import {decorateWiReferences} from "./wi_reference.js";
import {BASE_PATH, attachScrollEdges, beginOperation, equalNodes, isSelected, placeNodes, setText, timedFetch, formatUsd} from "./common.js";
import {createCurrentRead, responseFailure} from "./current_read.js";
import {holdFocus, itemsWith} from "./focus_keeper.js";
import {placeSessionEvent, renderSessionEvent} from "./session_event.js";

export const MISSING_REASON = "削除されたか、移動先を特定できません。一覧から記録を選び直してください。";

export function createSessionDetail({ENGINE_LABELS, sessionDiagnostic, formatTime, getSessions, onSelect, onMove, onMissing}) {
  let parentTrail = [];
  let renderLimit = 0;
  const DETAIL_PAGE_SIZE = 100;
  let currentDetail = null;
  let keptNavigation = null;
  let costDeferred = false;
  let waitingForList = true;
  const FOLLOW_TAIL_PX = 48;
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

  const shownValues = new WeakMap();

  function resultOf(event) {
    return !conversationOnly && Number.isInteger(event.result_index) ? currentDetail.events[event.result_index] : null;
  }

  // 長い記録は末尾だけを読むため、追記のたびに前の発話の番号と行がずれる。 pyfltr: allow-comment(外部制約)
  function eventValues(event) {
    const values = source => source && {...source, line: source.line != null, ordinal: 0, result_index: 0, report_index: 0};
    return JSON.stringify([values(event), values(resultOf(event))]);
  }

  function eventPlace(event, linkTarget) {
    return {
      linked: Boolean(matchesLinkTarget(event, linkTarget)),
      link: event.line != null && selected ? {href: eventUrl(event)} : null,
    };
  }

  function renderEvent(event, index, linkTarget, nested = false) {
    const result = nested ? null : resultOf(event);
    return renderSessionEvent(event, index, {
      formatTime, scope: detailEl, nested, ...eventPlace(event, linkTarget),
      renderResult: () => result && renderEvent(result, event.result_index, linkTarget, true),
    });
  }

  function updateEvent(block, event, index, linkTarget) {
    placeSessionEvent(block, event, index, eventPlace(event, linkTarget));
    const nested = block.querySelector(":scope > details[data-event-index]");
    if (nested) placeSessionEvent(nested, resultOf(event), event.result_index, eventPlace(resultOf(event), linkTarget));
  }

  function renderSubagents(detail, expanded) {
    const container = document.createElement("details");
    container.className = "subagents";
    container.open = Boolean(expanded);
    const heading = document.createElement("summary");
    heading.dataset.focusKey = "subagent-records";
    heading.dataset.marker = "end";
    heading.textContent = `サブエージェント（${detail.subagents.length}件）`;
    container.append(heading);
    for (const subagent of detail.subagents) {
      const item = document.createElement("button");
      item.type = "button";
      item.className = "subagent-item ui-bar ui-row ui-indent";
      item.dataset.inset = "";
      if (subagent.path) item.dataset.focusKey = subagent.path;
      // `parent_agent_id`は深さ2以上の記録にしか現れないため使わない。 pyfltr: allow-comment(外部制約)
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

  function captureDetailState() {
    const blocks = Map.groupBy(detailEl.querySelectorAll(":scope > details[data-event-index]"), block => shownValues.get(block));
    const restoreFocus = holdFocus(detailEl, {items: itemsWith("data-event-index"), fallback: () => detailTitleEl});
    return {blocks, restoreFocus, renderLimit, scrollTop: detailEl.parentElement.scrollTop,
      subagentsOpen: detailEl.querySelector(".subagents")?.open};
  }

  function renderCost(detail) {
    const cost = waitingForList ? null : detailCost(detail);
    const text = costText(cost, Boolean(detail.cost_pending || (waitingForList && detail.cost)));
    setText(detailUsageEl, cost ? `${text}（${cost.own ? "この記録" : "子孫を含む"}）` : text);
    detailUsageEl.title = cost ? "API料金で換算した推定費用" : "";
  }

  // 推定費用は子孫の全記録を読むため、本文の表示を待たせないよう別のリクエストで取得する。  //
  // 子孫の多い記録では算出に十数秒かかるため、算出中に記録が追記されても結果を捨てず、表示中の同じ記録へ反映する。  //
  // pyfltr: allow-comment(判断の理由)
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
  function eventBlocks(end, preserved) {
    const linkTarget = linkTargetFromUrl();
    const rows = visibleEvents.slice(renderLimit, end).map(({event, index}) => {
      const values = eventValues(event);
      return {event, index, values, kept: preserved?.blocks.get(values)?.shift()};
    });
    const replaced = [...(preserved?.blocks.values() ?? [])].flat();
    const openStates = new Map(replaced.flatMap(block => [block, ...block.querySelectorAll("details[data-event-index]")])
      .map(block => [block.dataset.eventIndex, block.open]));
    renderLimit = Math.max(renderLimit, end);
    return rows.map(({event, index, values, kept}) => {
      if (kept) {
        updateEvent(kept, event, index, linkTarget);
        return kept;
      }
      const block = renderEvent(event, index, linkTarget);
      shownValues.set(block, values);
      block.open = openStates.get(String(index)) ?? block.open;
      const nested = block.querySelector("details[data-event-index]");
      if (nested) nested.open = openStates.get(nested.dataset.eventIndex) ?? nested.open;
      return block;
    });
  }
  function appendEvents(end) {
    detailEl.append(...eventBlocks(end));
    updateScrollEdges();
  }
  // 読んでいる発話の判定は、scrollToEventの着地位置（帯の下端から発話のscroll-marginだけ離した位置）を基準にする。
  // pyfltr: allow-comment(判断の理由)
  function currentPosition() {
    const blocks = [...detailEl.querySelectorAll(":scope > [data-event-index]")];
    if (!blocks.length) return 0;
    const scroller = detailScroller();
    const scrollerTop = scroller.getBoundingClientRect().top + scroller.clientTop;
    const toolbarBottom = document.getElementById("session-reading").getBoundingClientRect().bottom;
    const landingMargin = Number.parseFloat(getComputedStyle(blocks[0]).scrollMarginBlockStart);
    const top = Math.ceil(Math.max(toolbarBottom, scrollerTop) + landingMargin);
    // 発話は間隔を空けずに並ぶため、移動先の直前の発話の下端は着地位置と小数点以下でずれうる。
    // pyfltr: allow-comment(外部制約)
    return blocks.find(block => block.getBoundingClientRect().bottom > top + 1)?.dataset.eventIndex ?? 0;
  }
  function holdReadingBlock() {
    const top = detailScroller().getBoundingClientRect().top;
    const block = [...detailEl.querySelectorAll(":scope > [data-event-index]")]
      .find(item => item.getBoundingClientRect().bottom > top);
    const before = block?.getBoundingClientRect().top;
    return () => block?.isConnected ? block.getBoundingClientRect().top - before : 0;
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
    if (keptNavigation === "pending") keptNavigation = "positioned";
    scrollToEvent(target);
    return target;
  }
  function moveToUrlEvent() {
    const linkTarget = linkTargetFromUrl();
    if (!linkTarget) return false;
    const matches = currentDetail.events.flatMap((event, index) => matchesLinkTarget(event, linkTarget) ? [index] : []);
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
    if (target[0]) {
      scrollToEvent(target[0]);
      if (document.activeElement === document.body || document.activeElement === detailTitleEl) {
        target[0].querySelector(":scope > summary")?.focus({preventScroll: true});
      }
    }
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

  function setOrigin(host, startedAt) {
    setText(document.getElementById("session-origin"),
      [host, startedAt ? `開始 ${formatTime(startedAt)}` : ""].filter(Boolean).join(" · "));
  }

  function initialListReady() {
    waitingForList = false;
    if (currentDetail) renderHeading(currentDetail);
  }

  function renderHeading(detail) {
    const engineLabel = ENGINE_LABELS[detail.engine] || detail.engine;
    const entry = getSessions().find(item => isSelected(selected, item));
    setText(detailTitleEl, detail.session_name || entry?.label || engineLabel);
    setOrigin(detail.host, detail.started_at);
    setText(document.getElementById("session-context"),
      [detail.session_name || entry?.label ? engineLabel : "", detail.cwd || entry?.cwd].filter(Boolean).join(" · "));
    renderCost(detail);
  }

  function renderDetail(detail, preserved = null) {
    currentDetail = detail;
    renderHeading(detail);
    if (!preserved) detailEl.replaceChildren();
    const lead = [];

    if (parentTrail.length > 0) {
      lead.push(renderBack());
    }

    const usage = usageText(detail.usage);
    setText(recordFacts, usage ? `${detail.omitted_bytes ? "表示範囲の" : ""}トークン ${usage}` : "");

    if (Array.isArray(detail.subagents) && detail.subagents.length > 0) {
      lead.push(renderSubagents(detail, preserved?.subagentsOpen));
    } else if (detail.subagents_unavailable) {
      const note = document.createElement("div");
      note.className = "secondary-text";
      appendUnavailable(note, sessionDiagnostic(detail, "サブエージェントの一覧を取得できません（リモートホストのdotfilesを更新すると表示されます）"));
      lead.push(note);
    }

    if (detail.broken_lines > 0) {
      const broken = document.createElement("p");
      broken.className = "session-warning secondary-text";
      broken.textContent = `解析できない行が${detail.broken_lines}件あります`;
      lead.push(broken);
    }

    if (detail.omitted_bytes > 0) {
      const omitted = document.createElement("p");
      omitted.className = "session-omitted secondary-text";
      omitted.textContent = "これより前の記録は省略しています";
      lead.push(omitted);
    }

    visibleEvents = detailEvents(detail);
    renderLimit = 0;
    if (!visibleEvents.length) {
      const empty = document.createElement("p");
      empty.className = "empty-state";
      empty.textContent = conversationOnly ? "表示できる会話はありません。" : "表示できる発話や操作はありません。";
      lead.push(empty);
    }
    setReadingControlsVisible(true);
    placeNodes(detailEl, [
      ...equalNodes(detailEl.querySelectorAll(":scope > :not([data-event-index])"), lead),
      ...eventBlocks(preserved ? preserved.renderLimit : DETAIL_PAGE_SIZE, preserved),
    ]);
    updateScrollEdges();
    preserved?.restoreFocus();
    refreshSearch(false, preserved ? searchMatches[searchPosition] : null);
    detailScroller().scrollTop = preserved ? preserved.scrollTop : 0;
    renderEventsNearEnd();
  }

  function renderEventsNearEnd() {
    const scroller = detailScroller();
    if (!currentDetail || !scroller.clientHeight) return;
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
  function scrollToEvent(target) {
    const scroller = detailScroller();
    const toolbar = document.getElementById("session-reading");
    const covered = toolbar.hidden ? 0 : toolbar.offsetHeight;
    const margin = parseFloat(getComputedStyle(target).scrollMarginBlockStart) || 0;
    const distance = () => target.getBoundingClientRect().top - scroller.getBoundingClientRect().top - covered - margin;
    scroller.scrollTop += distance();
    while (renderLimit < visibleEvents.length && distance() > 1) {
      appendEvents(renderLimit + DETAIL_PAGE_SIZE);
      scroller.scrollTop += distance();
    }
  }

  function isReadingTail() {
    if (!currentDetail || renderLimit < visibleEvents.length) return false;
    const scroller = detailScroller();
    return scroller.clientHeight > 0 && scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= FOLLOW_TAIL_PX;
  }

  function refuseDetail(error, {first, failure}) {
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

  // Codexはスレッドのアーカイブと解除で記録を別の保存先へ移す。 pyfltr: allow-comment(外部制約)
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
    screen: "sessions", key: "detail", message: "セッションの詳細を取得できません。", kept: true,
    keptLoading: () => [detailTitleEl, "記録を読み込み中"],
    read: async (_target, {signal, opening, options, kept}) => {
      const response = await timedFetch(
        "sessions", `${BASE_PATH}/api/sessions/detail?${new URLSearchParams(selected).toString()}`, {fresh: true, signal, kept, urgent: opening}, options.timing
      );
      if (!response.ok) throw responseFailure(response);
      return response.text();
    },
    identity: text => text,
    show: showDetail,
    unchanged: () => {
      keptNavigation = null;
      renderHeading(currentDetail);
      loadDeferredCost();
    },
    refuse: refuseDetail,
    beforeNotice: () => { detailEl.querySelector(":scope > .inline-loading")?.remove(); },
    scroller: () => detailScroller(),
  });

  function showDetail(text, context) {
    const detail = JSON.parse(text);
    if (context.kept) {
      renderDetail(detail);
      if (linkTargetFromUrl()) keptNavigation = moveToUrlEvent() ? "positioned" : "pending";
      return;
    }
    followPath(detail.path);
    costDeferred = Boolean(detail.cost_pending);
    if (!currentDetail) {
      renderDetail(detail);
      context.positioned = moveToUrlEvent();
      loadDeferredCost();
      return;
    }
    // 先頭が省略される記録では、追記で先頭が外れ、件数が増えないことがある。 pyfltr: allow-comment(外部制約)
    const added = detail.events.length > currentDetail.events.length || detail.omitted_bytes > currentDetail.omitted_bytes;
    const navigation = keptNavigation;
    keptNavigation = null;
    const readingTail = navigation !== "positioned" && isReadingTail();
    if (detail.cost_pending && currentDetail.cost && currentDetail.path === detail.path && currentDetail.host === detail.host) {
      detail.cost = currentDetail.cost;
    }
    const movedDistance = holdReadingBlock();
    renderDetail(detail, {...captureDetailState(), renderLimit: readingTail ? detail.events.length : renderLimit});
    loadDeferredCost();
    if (navigation === "pending" && moveToUrlEvent()) {
      context.positioned = true;
      return;
    }
    if (readingTail && added) {
      const scroller = detailScroller();
      scroller.scrollTop = scroller.scrollHeight;
      context.positioned = true;
      return;
    }
    const moved = movedDistance();
    if (moved) {
      detailRead.moveTo(detailScroller().scrollTop + moved);
      context.positioned = true;
    }
  }

  async function openSession(host, engine, path, trail = [], updateUrl = true, focusDetail = true) {
    // ブラウザーの同じホストへの同時接続数は限られ（HTTP/1.1で6本、うち1本は更新通知が使う）、  //
    // 別の記録の算出の長いリクエストを残すと、次の詳細の取得が接続の空きを待つ。  // pyfltr: allow-comment(外部制約)
    if (!isSelected(costRead.target, {host, engine, path})) costRead.leave();
    selected = { host, engine, path };
    if (updateUrl && location.pathname.endsWith("/sessions")) {
      const url = new URL(location.href);
      const search = url.searchParams.get("q");
      url.search = new URLSearchParams({host, engine, path, ...(search ? {q: search} : {})}).toString();
      history.pushState({atkSession: true}, "", url);
    }
    parentTrail = trail;
    keptNavigation = null;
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
    new ResizeObserver(renderEventsNearEnd).observe(detailScroller());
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
    followPath: path => {
      if (selected && selected.path !== path) detailRead.outdate();
      followPath(path);
    }};
}
