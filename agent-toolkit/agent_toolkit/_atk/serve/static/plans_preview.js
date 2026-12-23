import {BASE_PATH, beginOperation, diagnostic, readFailure, recordUpdateSuccess, setDisplayedReadError, setUpdateError, timedFetch} from "./common.js";
import {bindCopyButton, resetCopyButton} from "./copy_button.js";
import {decorateWiReferences} from "./wi_reference.js";

export function createPlanPreview({
  filePageUrl, fileQuery, fileSelectionFromUrl, fileSource, getFiles, getRootDirs,
  isMobileViewport, refreshFiles, renderFiles, showPlanList,
}) {
  const selection = {host: null, source: "", path: null};
  // 図の描画まで終えたHTMLだけを記憶し、再同期で同じ内容なら開いた要素・図・読み位置を保つ。 pyfltr: allow-comment
  let appliedPreviewHtml = null;

  let mermaidLoadPromise = null;
  const MERMAID_CDN_URL = "https://cdn.jsdelivr.net/npm/mermaid@12.0.0/dist/mermaid.min.js";
  const MERMAID_CDN_INTEGRITY = "sha384-xzghz1GQ5u9HCpVskeDPqMsdogD1yvuMQbEK53+wi+G70+6J1AG0L2cfi9PHjDWI";
  // CDNが応答を返さないと読込は完了も失敗もせず、プレビューが描画中のまま戻らない。上限を過ぎたら図の位置へエラーを表示する。 pyfltr: allow-comment
  const MERMAID_LOAD_TIMEOUT_MS = 30000;
  const PREVIEW_LOADING_DELAY_MS = 500;
  const MISSING_SELECTION_MESSAGE = "選択した処理対象WI一覧は見つかりません。";
  let previewGeneration = 0;
  // pyfltr: allow-comment 進行中の本文の読み取り。取り直しは、これが結果（失敗の表示を含む）を出し終えてから始め、途中で置き換えない。
  let previewRead = null;
  let previewLoadingTimer = null;
  let previewObjectUrls = new Set();
  // 書きかけの本文や失敗の表示は低く、読む位置が切り詰められる。その後に読者が動かしていなければ、次の本文で元の位置へ戻す。 pyfltr: allow-comment
  let reading = {position: 0, shown: 0};

  function previewScroller() {
    return document.getElementById("preview").closest("main");
  }

  function readingPosition() {
    const {scrollTop} = previewScroller();
    return scrollTop === reading.shown ? reading.position : scrollTop;
  }

  function moveReading(position) {
    const scroller = previewScroller();
    scroller.scrollTop = position;
    const shown = scroller.scrollTop;
    // 一覧の裏に隠れている間は位置を置けない。覚えたままにすると、開いて先頭から読み始めた後の更新で飛ぶ。 pyfltr: allow-comment
    const isRendered = scroller.getClientRects().length > 0;
    reading = {position: isRendered ? position : shown, shown};
  }

  // 画面が位置を動かした時のイベントでは値が`shown`と一致する。一致しなければ読者が動かしたので、覚えた位置を捨てる。 pyfltr: allow-comment
  function followReader() {
    const {scrollTop} = previewScroller();
    if (scrollTop !== reading.shown) reading = {position: scrollTop, shown: scrollTop};
  }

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

  async function applyPreviewHtml(html, scrollTop, generation) {
    if (generation !== previewGeneration) return;
    revokePreviewObjectUrls();
    const preview = document.getElementById("preview");
    const position = scrollTop ?? readingPosition();
    preview.innerHTML = html;
    decorateWiReferences(preview);
    appliedPreviewHtml = null;
    for (const link of preview.querySelectorAll("a[data-plan-path]")) {
      link.href = filePageUrl(selection.host, link.dataset.planPath, selection.source);
    }
    moveReading(position);
    renderSvgDiagrams(preview.querySelectorAll(".diagram-svg"));
    const mermaid = preview.querySelectorAll(".mermaid-output");
    // 待つ図がない本文は、待っていた再取得が同じ本文を描き直して読む位置を戻さないよう、すぐ適用済みにする。 pyfltr: allow-comment
    if (mermaid.length > 0) {
      await (renderMermaidDiagrams(mermaid, generation));
      if (generation !== previewGeneration) return;
    }
    appliedPreviewHtml = html;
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

  async function renderMermaidDiagrams(nodes, generation) {
    let api;
    try {
      api = await (loadMermaid());
    } catch (error) {
      if (generation !== previewGeneration) return;
      for (const node of nodes) showDiagramError(node.closest("figure"), error.message);
      return;
    }
    if (generation !== previewGeneration) return;
    for (const node of nodes) {
      const source = node.textContent;
      try {
        await (api.run({nodes: [node]}));
        disableMermaidNavigation(node);
        placeDiagramStylesInLayer(node);
        if (generation !== previewGeneration) return;
      } catch (_) {
        if (generation !== previewGeneration) return;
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
        // 同じHTMLの再同期では画像DOMとURLを再利用し、プレビュー更新の世代だけが進む。 pyfltr: allow-comment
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
  function beginPreviewLoading(generation) {
    if (previewLoadingTimer !== null) clearTimeout(previewLoadingTimer);
    const indicator = document.getElementById("plans-loading-indicator");
    const preview = document.getElementById("preview");
    indicator.hidden = true;
    preview.setAttribute("aria-busy", "true");
    previewLoadingTimer = setTimeout(() => {
      if (generation !== previewGeneration) return;
      previewLoadingTimer = null;
      indicator.hidden = false;
    }, PREVIEW_LOADING_DELAY_MS);
  }

  function endPreviewLoading(generation) {
    if (generation !== previewGeneration) return;
    if (previewLoadingTimer !== null) clearTimeout(previewLoadingTimer);
    previewLoadingTimer = null;
    document.getElementById("plans-loading-indicator").hidden = true;
    document.getElementById("preview").setAttribute("aria-busy", "false");
  }

  function showPreviewError(retry, code = 503, kind) {
    const failure = readFailure(code, kind);
    if (failure === "temporary") {
      setDisplayedReadError("plans", "preview", "処理対象WI一覧の本文を取得できません。", retry);
      return;
    }
    setUpdateError("plans", "preview");
    const position = readingPosition();
    document.getElementById("preview").replaceChildren();
    appliedPreviewHtml = null;
    const status = document.getElementById("plans-selection-status");
    status.textContent = failure === "unknown" ? "本文を読む処理に不具合があり、表示できません。「atk serve」のログに原因が残っています。" :
      code === 403 ? "処理対象WI一覧の本文を読む権限がありません。" : "処理対象WI一覧の本文を取得できません。";
    status.hidden = false;
    const alert = document.createElement("p");
    alert.setAttribute("role", "status");
    alert.textContent = status.textContent;
    document.getElementById("preview").append(alert);
    moveReading(position);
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
    setUpdateError("plans", "preview");
    selection.host = null;
    selection.source = "";
    selection.path = null;
    clearCopyResult();
    document.getElementById("copy-btn").disabled = true;
    document.getElementById("copy-path-btn").disabled = true;
    if (clearUrl && fileSelectionFromUrl()) history.replaceState({atkPlan: true}, "", `${BASE_PATH}/wi-processing-lists`);
    const preview = document.getElementById("preview");
    preview.replaceChildren();
    appliedPreviewHtml = null;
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

  function beginPreviewRead() {
    let finish;
    const read = new Promise(resolve => { finish = resolve; });
    previewRead = read;
    return () => {
      if (previewRead === read) previewRead = null;
      finish();
    };
  }

  async function updatePreview(timing = {}) {
    while (previewRead) await previewRead;
    if (!selection.path || !selection.host) return;
    const generation = ++previewGeneration;
    const finishRead = beginPreviewRead();
    beginPreviewLoading(generation);
    try {
      const res = await timedFetch(
        "plans", BASE_PATH + "/api/plans/file?" + fileQuery(selection.host, selection.path, selection.source), {fresh: true}, timing
      );
      if (generation !== previewGeneration) return;
      if (res.status === 404) {
        showMissingSelection();
        return;
      }
      if (!res.ok) {
        showPreviewError(updatePreview, res.status, res.headers.get("X-Atk-Read-Failure"));
        return;
      }
      const html = await (res.text());
      if (generation !== previewGeneration) return;
      recordUpdateSuccess("plans", "preview");
      finishRead();
      document.getElementById("plans-selection-status").hidden = true;
      if (html === appliedPreviewHtml) return;
      await (applyPreviewHtml(html, null, generation));
    } catch (error) {
      if (generation === previewGeneration) showPreviewError(updatePreview);
    } finally {
      finishRead();
      endPreviewLoading(generation);
    }
  }

  async function openFile(host, path, source, focusDetail = true) {
    // 一覧はSSEで同期する。選択のたびに取り直さず、プレビューまでの往復を減らす。 pyfltr: allow-comment
    if (host !== selection.host || path !== selection.path || (source || "") !== selection.source) {
      setUpdateError("plans", "preview");
      clearCopyResult();
      document.getElementById("preview").replaceChildren();
      appliedPreviewHtml = null;
    }
    selection.host = host;
    selection.source = source || "";
    selection.path = path;
    const sidebarStatus = document.getElementById("plans-selection-status");
    sidebarStatus.hidden = true;
    sidebarStatus.textContent = "";
    const candidates = getFiles().filter(f => f.host === host && f.path === path);
    if (!source && candidates.length > 1) {
      const generation = ++previewGeneration;
      endPreviewLoading(generation);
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
    moveReading(0);
    if (focusDetail && isMobileViewport()) document.getElementById("plan-title").focus();
    const generation = ++previewGeneration;
    const finishRead = beginPreviewRead();
    beginPreviewLoading(generation);
    // 所要は選択からプレビューの表示（Mermaidなどの非同期の図の描画を含む）までを1件の操作として残す。 pyfltr: allow-comment
    const operation = beginOperation("plans", "open-file", {trigger: "click"});
    let outcome = "ok";
    try {
      const res = await timedFetch("plans", BASE_PATH + "/api/plans/file?" + fileQuery(host, path, selection.source), {}, operation.timing);
      if (generation !== previewGeneration) {
        outcome = "superseded";
        return;
      }
      if (res.status === 404) {
        showMissingSelection();
        moveReading(0);
        return;
      }
      if (!res.ok) {
        showPreviewError(updatePreview, res.status, res.headers.get("X-Atk-Read-Failure"));
        moveReading(0);
        return;
      }
      const html = await (res.text());
      if (generation !== previewGeneration) {
        outcome = "superseded";
        return;
      }
      recordUpdateSuccess("plans", "preview");
      finishRead();
      await (applyPreviewHtml(html, 0, generation));
      if (generation !== previewGeneration) outcome = "superseded";
    } catch (error) {
      outcome = "error";
      if (generation === previewGeneration) showPreviewError(updatePreview);
    } finally {
      finishRead();
      endPreviewLoading(generation);
      operation.end(outcome);
    }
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
    get generation() { return previewGeneration; },
    beginPreviewLoading, bindCopyButtons, followReader, openFile,
    planTarget, updateCopyPathButton, updatePlanIdentity, updatePreview,
  };
}
