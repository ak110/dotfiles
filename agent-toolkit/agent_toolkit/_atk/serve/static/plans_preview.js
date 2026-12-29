import {BASE_PATH, SERVE_HOST, beginOperation, diagnostic, mergeDocument, timedFetch} from "./common.js";
import {bindCopyButton, resetCopyButton} from "./copy_button.js";
import {createCurrentRead, responseFailure} from "./current_read.js";
import {holdFocus} from "./focus_keeper.js";
import {decorateWiReferences} from "./wi_reference.js";

export function createPlanPreview({
  filePageUrl, openedPageUrl, fileQuery, fileSelectionFromUrl, fileSource, getFiles, getRootDirs,
  isMobileViewport, refreshFiles, renderFiles, showPlanList,
}) {
  const selection = {host: null, source: "", path: null};
  let mermaidLoadPromise = null;
  const MERMAID_CDN_URL = "https://cdn.jsdelivr.net/npm/mermaid@12.0.0/dist/mermaid.min.js";
  const MERMAID_CDN_INTEGRITY = "sha384-xzghz1GQ5u9HCpVskeDPqMsdogD1yvuMQbEK53+wi+G70+6J1AG0L2cfi9PHjDWI";
  // CDNが応答を返さないと読込は完了も失敗もせず、プレビューが描画中のまま戻らない。 pyfltr: allow-comment(外部制約)
  const MERMAID_LOAD_TIMEOUT_MS = 30000;
  const PREVIEW_LOADING_DELAY_MS = 500;
  const MISSING_SELECTION_MESSAGE = "選択したレビューの記録は見つかりません。";
  let previewLoading = false;
  let previewLoadingTimer = null;
  let previewObjectUrls = new Set();
  const previewRead = createCurrentRead({
    screen: "plans", key: "preview", message: "レビューの記録の本文を取得できません。",
    read: readPreview, identity: html => html, show: showPreview, unchanged: hideSelectionStatus, refuse: refusePreview, beforeNotice: showUnreadPreview, kept: true,
    scroller: () => document.getElementById("preview").closest("main"),
    onBusy: ({reading}) => setPreviewLoading(reading),
  });

  function rootEntries(host) {
    const value = getRootDirs()[host];
    if (!value) return {};
    if (value.root || value.portable_root || value.source_id) {
      return {[value.source_id || ""]: value};
    }
    return value;
  }

  function rootInfo(host, source) {
    return rootEntries(host)[source || ""] || null;
  }

  function planTarget(host = selection.host, source = selection.source, path = selection.path) {
    const info = rootInfo(host, source);
    const root = info?.portable_root || info?.root || "";
    return path && root ? `${root}/${path}` : path || root;
  }

  function planDiagnostic(reason, browser = false) {
    const target = browser ? `${selection.host} / ${planTarget()}` : planTarget();
    return diagnostic("レビューの記録", browser ? "ブラウザー" : selection.host, target, reason);
  }

  function updateCopyPathButton(host, source) {
    updatePlanIdentity();
    if (!source) {
      document.getElementById("copy-path-btn").disabled = !(host in getRootDirs());
      return;
    }
    document.getElementById("copy-path-btn").disabled = !rootInfo(host, source);
  }

  function updatePlanIdentity() {
    const heading = document.getElementById("plan-title");
    heading.textContent = selection.host && selection.path
      ? selection.path.split(/[\\/]/u).at(-1) || selection.path
      : "レビューの記録を選ぶ";
    document.getElementById("plan-source-identity").textContent = selection.host && selection.path
      ? `${selection.host} · ${planTarget()}`
      : "";
  }

  async function readPreview({host, path, source}, {signal, opening, options, kept}) {
    const response = await timedFetch(
      "plans", `${BASE_PATH}/api/review-records/file?${fileQuery(host, path, source)}`, {fresh: true, signal, kept, urgent: opening}, options.timing
    );
    if (!response.ok) {
      const failure = responseFailure(response);
      // この見出しは「atk serve」だけが付ける。付いた失敗では、応答しないのは記録を持つ別の端末である。
      // pyfltr: allow-comment(判断の理由)
      throw Object.assign(failure, failure.kind && host !== SERVE_HOST ? {hosts: [host]} : {});
    }
    return response.text();
  }

  function hideSelectionStatus() {
    document.getElementById("plans-selection-status").hidden = true;
  }

  function showPreview(html, {opening, isCurrent, replacesKept}) {
    hideSelectionStatus();
    revokePreviewObjectUrls();
    const preview = document.getElementById("preview");
    const restoreFocus = holdFocus(preview, {fallback: () => document.getElementById("plan-title")});
    const content = document.createElement("div");
    content.innerHTML = html;
    decorateWiReferences(content);
    for (const link of content.querySelectorAll("a[data-plan-path]")) {
      link.href = filePageUrl(selection.host, link.dataset.planPath, selection.source);
    }
    // 図は描き終わるまで縮むため、段落を残すと、ブラウザーの位置の補正で読んでいる所がずれる。 pyfltr: allow-comment(外部制約)
    const drawsDiagrams = content.querySelector(".diagram-svg, .mermaid-output") !== null;
    if (drawsDiagrams || opening && !replacesKept) preview.replaceChildren(...content.childNodes);
    else mergeDocument(preview, [...content.children]);
    decorateWiReferences(preview);
    restoreFocus();
    if (opening && !replacesKept) previewRead.moveTo(0);
    renderSvgDiagrams(preview.querySelectorAll(".diagram-svg"));
    const mermaid = preview.querySelectorAll(".mermaid-output");
    return mermaid.length > 0 ? renderMermaidDiagrams(mermaid, isCurrent) : undefined;
  }

  function loadMermaid() {
    if (mermaidLoadPromise) return mermaidLoadPromise;
    const loading = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      const timer = setTimeout(() => {
        script.onload = null;
        script.onerror = null;
        script.remove();
        reject(new Error(`Mermaidの読み込みが${MERMAID_LOAD_TIMEOUT_MS / 1000}秒以内に終わりませんでした`));
      }, MERMAID_LOAD_TIMEOUT_MS);
      script.src = MERMAID_CDN_URL;
      script.integrity = MERMAID_CDN_INTEGRITY;
      script.crossOrigin = "anonymous";
      script.onload = () => {
        clearTimeout(timer);
        window.mermaid.initialize({
          startOnLoad: false,
          securityLevel: "strict",
        });
        resolve(window.mermaid);
      };
      script.onerror = () => {
        clearTimeout(timer);
        reject(new Error("Mermaidの読み込みに失敗しました"));
      };
      document.head.appendChild(script);
    });
    mermaidLoadPromise = loading.catch((error) => {
      mermaidLoadPromise = null;
      throw error;
    });
    return mermaidLoadPromise;
  }

  async function renderMermaidDiagrams(nodes, isCurrent) {
    let api;
    try {
      api = await (loadMermaid());
    } catch (error) {
      if (!isCurrent()) return;
      for (const node of nodes) showDiagramError(node.closest("figure"), error.message);
      return;
    }
    if (!isCurrent()) return;
    for (const node of nodes) {
      const source = node.textContent;
      try {
        await (api.run({nodes: [node]}));
        disableMermaidNavigation(node);
        placeDiagramStylesInLayer(node);
        if (!isCurrent()) return;
      } catch (_) {
        if (!isCurrent()) return;
        node.textContent = source;
        showDiagramError(node.closest("figure"), "Mermaid図を描画できませんでした。元の記述を文字のまま表示しています。");
      }
    }
  }

  // Mermaidが図に埋め込むstyle要素は層の外にあると全ての層に勝つため、外から取り込む見た目の層（vendor）へ入れる。
  // pyfltr: allow-comment(外部制約)
  function placeDiagramStylesInLayer(node) {
    for (const style of node.querySelectorAll("style")) style.textContent = `@layer vendor {\n${style.textContent}\n}`;
  }

  function disableMermaidNavigation(node) {
    for (const anchor of node.querySelectorAll("a")) {
      anchor.removeAttribute("href");
      anchor.removeAttribute("xlink:href");
      anchor.removeAttribute("target");
    }
  }

  function renderSvgDiagrams(figures) {
    const target = fileQuery(selection.host, selection.path, selection.source);
    for (const figure of figures) {
      const source = figure.querySelector(".diagram-source pre").textContent;
      const image = figure.querySelector(".svg-output");
      const url = URL.createObjectURL(new Blob([source], {type: "image/svg+xml"}));
      previewObjectUrls.add(url);
      image.onerror = () => {
        if (figure.isConnected && target === fileQuery(selection.host, selection.path, selection.source)) {
          showDiagramError(figure, "SVG図を描画できませんでした。「ソース」で元の記述を読めます。");
        }
      };
      image.src = url;
    }
  }

  function revokePreviewObjectUrls() {
    for (const url of previewObjectUrls) URL.revokeObjectURL(url);
    previewObjectUrls.clear();
  }

  function showDiagramError(figure, message) {
    let error = figure.querySelector(".diagram-error");
    if (!error) {
      error = document.createElement("p");
      error.className = "diagram-error";
      figure.appendChild(error);
    }
    error.textContent = planDiagnostic(message, true);
    error.hidden = false;
  }

  function setPreviewLoading(loading) {
    if (loading === previewLoading) return;
    previewLoading = loading;
    clearTimeout(previewLoadingTimer);
    const indicator = document.getElementById("plans-loading-indicator");
    indicator.hidden = true;
    document.getElementById("preview").setAttribute("aria-busy", String(loading));
    if (loading) previewLoadingTimer = setTimeout(() => { indicator.hidden = false; }, PREVIEW_LOADING_DELAY_MS);
  }

  function showUnreadPreview(error, {opening, replacesKept}) {
    const alreadyShown = !document.getElementById("plans-selection-status").hidden;
    if (opening && !replacesKept && !alreadyShown) refusePreview(error, {opening, failure: "temporary"});
  }

  function refusePreview(error, {opening, failure}) {
    if (failure === "missing") {
      showMissingSelection();
      return;
    }
    const status = document.getElementById("plans-selection-status");
    status.textContent = failure === "unknown" ? "本文を読む処理に不具合があり、表示できません。「atk serve」のログに原因が残っています。" :
      error.status === 403 ? "レビューの記録の本文を読む権限がありません。" : "レビューの記録の本文を取得できません。";
    status.hidden = false;
    const alert = document.createElement("p");
    alert.setAttribute("role", "status");
    alert.textContent = status.textContent;
    document.getElementById("preview").replaceChildren(alert);
    if (opening) previewRead.moveTo(0);
  }

  function showCopyError(message) {
    const alert = document.getElementById("plan-copy-alert");
    alert.textContent = message;
    alert.hidden = !message;
  }

  function clearCopyResult() {
    showCopyError("");
    document.getElementById("plan-copy-status").textContent = "";
    for (const id of ["copy-btn", "copy-path-btn"]) resetCopyButton(document.getElementById(id));
  }

  function showMissingSelection(message = planDiagnostic(MISSING_SELECTION_MESSAGE), clearUrl = true) {
    const focus = document.querySelector("#plans-app main").contains(document.activeElement);
    previewRead.leave();
    selection.host = null;
    selection.source = "";
    selection.path = null;
    updatePlanIdentity();
    clearCopyResult();
    document.getElementById("copy-btn").disabled = true;
    document.getElementById("copy-path-btn").disabled = true;
    if (clearUrl && fileSelectionFromUrl()) history.replaceState({atkPlan: true}, "", openedPageUrl(`${BASE_PATH}/wi-processing-lists`));
    const preview = document.getElementById("preview");
    preview.replaceChildren();
    const status = document.createElement("div");
    status.setAttribute("role", "status");
    status.textContent = message;
    preview.append(status);
    const sidebarStatus = document.getElementById("plans-selection-status");
    sidebarStatus.textContent = message;
    sidebarStatus.hidden = false;
    if (isMobileViewport()) showPlanList();
    if (focus) {
      const search = document.getElementById("plans-filter");
      search.focus();
      search.closest(".browse-search-field").setAttribute("data-dismissed", "");
    }
    void refreshFiles();
  }

  async function openFile(host, path, source, focusDetail = true) {
    if (host !== selection.host || path !== selection.path || (source || "") !== selection.source) {
      clearCopyResult();
      document.getElementById("preview").replaceChildren();
    }
    selection.host = host;
    selection.source = source || "";
    selection.path = path;
    const sidebarStatus = document.getElementById("plans-selection-status");
    sidebarStatus.hidden = true;
    sidebarStatus.textContent = "";
    const candidates = getFiles().filter(f => f.host === host && f.path === path);
    if (!source && candidates.length > 1) {
      showMissingSelection("同名の記録があります。一覧から保存元を選んでください。", false);
      renderFiles();
      return;
    }
    if (!source && candidates.length === 1) selection.source = fileSource(candidates[0]);
    if (fileSelectionFromUrl()) {
      history.replaceState({atkPlan: true}, "", openedPageUrl(filePageUrl(host, path, selection.source)));
    }
    document.getElementById("copy-btn").disabled = false;
    updateCopyPathButton(host, selection.source);
    renderFiles();
    if (focusDetail) document.getElementById("plans-app").dataset.view = "detail";
    const operation = beginOperation("plans", "open-file", {trigger: "click"});
    const reading = previewRead.open({...selection}, {timing: operation.timing});
    previewRead.moveTo(0);
    if (focusDetail && isMobileViewport()) document.getElementById("plan-title").focus();
    operation.end((await reading).outcome);
  }

  async function readSelectedRaw() {
    const {host, path, source} = selection;
    const res = await timedFetch("plans", BASE_PATH + "/api/review-records/raw?" + fileQuery(host, path, source), {prompt: true});
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.text();
  }

  function selectedAbsolutePath() {
    const info = rootInfo(selection.host, selection.source);
    if (!info) throw new Error("保存元の情報がありません");
    return info.portable_root + "/" + selection.path;
  }

  function bindCopyButtons() {
    const shared = {status: document.getElementById("plan-copy-status"), fail: showCopyError};
    bindCopyButton(document.getElementById("copy-btn"), {...shared, key: "plan-body", label: () => "本文", read: readSelectedRaw});
    bindCopyButton(document.getElementById("copy-path-btn"),
      {...shared, key: "plan-path", icon: "clipboard-copy", label: () => "パス", read: selectedAbsolutePath});
  }

  return {
    selection,
    get used() { return previewRead.used; },
    showLoading: () => setPreviewLoading(true),
    updatePreview: timing => previewRead.refresh({timing}),
    bindCopyButtons, openFile, planTarget, updateCopyPathButton, updatePlanIdentity,
  };
}
