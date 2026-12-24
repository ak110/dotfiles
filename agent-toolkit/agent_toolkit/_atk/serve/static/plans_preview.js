import {BASE_PATH, beginOperation, diagnostic, timedFetch} from "./common.js";
import {bindCopyButton, resetCopyButton} from "./copy_button.js";
import {createCurrentRead, responseFailure} from "./current_read.js";
import {decorateWiReferences} from "./wi_reference.js";

export function createPlanPreview({
  filePageUrl, fileQuery, fileSelectionFromUrl, fileSource, getFiles, getRootDirs,
  isMobileViewport, refreshFiles, renderFiles, showPlanList,
}) {
  const selection = {host: null, source: "", path: null};
  let mermaidLoadPromise = null;
  const MERMAID_CDN_URL = "https://cdn.jsdelivr.net/npm/mermaid@12.0.0/dist/mermaid.min.js";
  const MERMAID_CDN_INTEGRITY = "sha384-xzghz1GQ5u9HCpVskeDPqMsdogD1yvuMQbEK53+wi+G70+6J1AG0L2cfi9PHjDWI";
  // CDNが応答を返さないと読込は完了も失敗もせず、プレビューが描画中のまま戻らない。上限を過ぎたら図の位置へエラーを表示する。 pyfltr: allow-comment
  const MERMAID_LOAD_TIMEOUT_MS = 30000;
  const PREVIEW_LOADING_DELAY_MS = 500;
  const MISSING_SELECTION_MESSAGE = "選択した処理対象WI一覧は見つかりません。";
  let previewLoading = false;
  let previewLoadingTimer = null;
  let previewObjectUrls = new Set();
  const previewRead = createCurrentRead({
    screen: "plans", key: "preview", message: "処理対象WI一覧の本文を取得できません。",
    read: readPreview, identity: html => html, show: showPreview, unchanged: hideSelectionStatus, refuse: refusePreview,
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
    return diagnostic("処理対象WI一覧", browser ? "ブラウザー" : selection.host, target, reason);
  }

  function updateCopyPathButton(host, source) {
    updatePlanIdentity();
    if (!source) {
      // 旧単一root形式との互換。source IDが無い要求では従来のホスト判定を使う。 pyfltr: allow-comment
      document.getElementById("copy-path-btn").disabled = !(host in getRootDirs());
      return;
    }
    document.getElementById("copy-path-btn").disabled = !rootInfo(host, source);
  }

  function updatePlanIdentity() {
    const heading = document.getElementById("plan-title");
    heading.textContent = selection.host && selection.path
      ? selection.path.split(/[\\/]/u).at(-1) || selection.path
      : "処理対象WI一覧を選ぶ";
    document.getElementById("plan-source-identity").textContent = selection.host && selection.path
      ? `${selection.host} · ${planTarget()}`
      : "";
  }

  async function readPreview({host, path, source}, {signal, options}) {
    const response = await timedFetch(
      "plans", `${BASE_PATH}/api/plans/file?${fileQuery(host, path, source)}`, {fresh: true, signal}, options.timing
    );
    if (!response.ok) throw responseFailure(response);
    return response.text();
  }

  function hideSelectionStatus() {
    document.getElementById("plans-selection-status").hidden = true;
  }

  function showPreview(html, {opening, isCurrent}) {
    hideSelectionStatus();
    revokePreviewObjectUrls();
    const preview = document.getElementById("preview");
    preview.innerHTML = html;
    decorateWiReferences(preview);
    for (const link of preview.querySelectorAll("a[data-plan-path]")) {
      link.href = filePageUrl(selection.host, link.dataset.planPath, selection.source);
    }
    if (opening) previewRead.moveTo(0);
    renderSvgDiagrams(preview.querySelectorAll(".diagram-svg"));
    const mermaid = preview.querySelectorAll(".mermaid-output");
    return mermaid.length > 0 ? renderMermaidDiagrams(mermaid, isCurrent) : undefined;
  }

  function loadMermaid() {
    if (mermaidLoadPromise) return mermaidLoadPromise;
    const loading = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      const timer = setTimeout(() => {
        // 上限を過ぎた要素の遅れた完了は、次の読込と重ねて初期化しないよう無視する。 pyfltr: allow-comment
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
    // 失敗した読込は保持せず、次の描画で読み込み直す。一時的な失敗の後も、再表示で図を描画できる。 pyfltr: allow-comment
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

  // Mermaidが図に埋め込むstyle要素は層の外にあると全ての層に勝つため、外から取り込む見た目の層（vendor）へ入れる。 pyfltr: allow-comment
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
        // 同じ内容の読み直しでは画像DOMとURLを再利用するため、表示中の対象かだけを確かめる。 pyfltr: allow-comment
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

  // 本文の上に行を足すと読む位置がずれるため、読み込み表示は高さの変わらない操作の行の中に出す。 pyfltr: allow-comment
  function setPreviewLoading(loading) {
    if (loading === previewLoading) return;
    previewLoading = loading;
    clearTimeout(previewLoadingTimer);
    const indicator = document.getElementById("plans-loading-indicator");
    indicator.hidden = true;
    document.getElementById("preview").setAttribute("aria-busy", String(loading));
    if (loading) previewLoadingTimer = setTimeout(() => { indicator.hidden = false; }, PREVIEW_LOADING_DELAY_MS);
  }

  function refusePreview(error, {opening, failure}) {
    if (failure === "missing") {
      showMissingSelection();
      return;
    }
    const status = document.getElementById("plans-selection-status");
    status.textContent = failure === "unknown" ? "本文を読む処理に不具合があり、表示できません。「atk serve」のログに原因が残っています。" :
      error.status === 403 ? "処理対象WI一覧の本文を読む権限がありません。" : "処理対象WI一覧の本文を取得できません。";
    status.hidden = false;
    const alert = document.createElement("p");
    alert.setAttribute("role", "status");
    alert.textContent = status.textContent;
    document.getElementById("preview").replaceChildren(alert);
    if (opening) previewRead.moveTo(0);
  }

  // 本文を読み進めていても見えるよう、上端に留まる操作の行の中に出す。 pyfltr: allow-comment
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

  // 一覧の項目は外部操作（計画の保存による別rootへの移動や削除）で消え得る。同じ対象へは再試行しない。 pyfltr: allow-comment
  function showMissingSelection(message = planDiagnostic(MISSING_SELECTION_MESSAGE), clearUrl = true) {
    previewRead.leave();
    selection.host = null;
    selection.source = "";
    selection.path = null;
    clearCopyResult();
    document.getElementById("copy-btn").disabled = true;
    document.getElementById("copy-path-btn").disabled = true;
    if (clearUrl && fileSelectionFromUrl()) history.replaceState({atkPlan: true}, "", `${BASE_PATH}/wi-processing-lists`);
    const preview = document.getElementById("preview");
    preview.replaceChildren();
    const status = document.createElement("div");
    status.setAttribute("role", "status");
    status.textContent = message;
    preview.append(status);
    const sidebarStatus = document.getElementById("plans-selection-status");
    sidebarStatus.textContent = message;
    sidebarStatus.hidden = false;
    if (isMobileViewport()) showPlanList({focus: document.querySelector("#plans-app main").contains(document.activeElement)});
    void refreshFiles();
  }

  async function openFile(host, path, source, focusDetail = true) {
    // 一覧はSSEで同期する。選択のたびに取り直さず、プレビューまでの往復を減らす。 pyfltr: allow-comment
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
      showMissingSelection("同名の一覧があります。一覧から保存元を選んでください。", false);
      renderFiles();
      return;
    }
    if (!source && candidates.length === 1) selection.source = fileSource(candidates[0]);
    if (fileSelectionFromUrl()) {
      history.replaceState({atkPlan: true}, "", filePageUrl(host, path, selection.source));
    }
    document.getElementById("copy-btn").disabled = false;
    // 選択したrootの情報が未取得の間（リモート接続の確立前）はdisabledのまま保つ。 pyfltr: allow-comment
    updateCopyPathButton(host, selection.source);
    renderFiles();
    if (focusDetail) document.getElementById("plans-app").dataset.view = "detail";
    // 所要は選択からプレビューの表示（Mermaidなどの非同期の図の描画を含む）までを1件の操作として残す。 pyfltr: allow-comment
    const operation = beginOperation("plans", "open-file", {trigger: "click"});
    const reading = previewRead.open({...selection}, {timing: operation.timing});
    previewRead.moveTo(0);
    if (focusDetail && isMobileViewport()) document.getElementById("plan-title").focus();
    operation.end((await reading).outcome);
  }

  async function readSelectedRaw() {
    const {host, path, source} = selection;
    const res = await timedFetch("plans", BASE_PATH + "/api/plans/raw?" + fileQuery(host, path, source));
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.text();
  }

  function selectedAbsolutePath() {
    const info = rootInfo(selection.host, selection.source);
    if (!info) throw new Error("保存元の情報がありません");
    // 計画ディレクトリはホームと一致しないため、~ と%USERPROFILE%の置換基準はホームにする。 pyfltr: allow-comment
    if (info.portable_root) return info.portable_root + "/" + selection.path;
    if (info.os_type === "nt") {
      const winRoot = info.root.split("/").join("\\\\");
      const winHome = info.home.split("/").join("\\\\");
      const winRelative = selection.path.split("/").join("\\\\");
      return (winRoot + "\\\\" + winRelative).replace(winHome, "%USERPROFILE%");
    }
    return (info.root + "/" + selection.path).replace(info.home, "~");
  }

  function bindCopyButtons() {
    const shared = {status: document.getElementById("plan-copy-status"), fail: showCopyError};
    bindCopyButton(document.getElementById("copy-btn"), {...shared, key: "plan-body", label: () => "本文", read: readSelectedRaw});
    bindCopyButton(document.getElementById("copy-path-btn"),
      {...shared, key: "plan-path", icon: "clipboard-copy", label: () => "パス", read: selectedAbsolutePath});
  }

  return {
    selection,
    // 本文を開いたか、選択を外したことがあるか。 pyfltr: allow-comment
    get used() { return previewRead.used; },
    showLoading: () => setPreviewLoading(true),
    updatePreview: timing => previewRead.refresh({timing}),
    bindCopyButtons, openFile, planTarget, updateCopyPathButton, updatePlanIdentity,
  };
}
