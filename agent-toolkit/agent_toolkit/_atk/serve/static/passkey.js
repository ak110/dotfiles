// パスキーの登録と確認。ログイン画面も読み込むため、画面の部品（common.jsなど）には依存しない。 pyfltr: allow-comment

async function post(url, payload) {
  let response;
  try {
    response = await fetch(url, {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
      signal: AbortSignal.timeout(60_000),
    });
  } catch {
    throw new Error("atk serveに接続できませんでした。動いているかを確かめて、もう一度やり直してください。");
  }
  const data = await response.json().catch(() => ({}));
  if (response.ok) return data;
  const reason = (data.error ?? `処理できませんでした（HTTP ${response.status}）`).replace(/。$/, "");
  const error = new Error(`${reason}。${data.next_action ?? ""}`);
  error.code = data.code;
  throw error;
}

// このURLでパスキーを使えない理由。使えれば空文字列を返す。 pyfltr: allow-comment
export function unusableReason() {
  if (/^[\d.]+$|^\[/.test(location.hostname)) return "IPアドレスのURLではパスキーを使えません。";
  if (!globalThis.isSecureContext) return "パスキーはHTTPSのURLか、localhostのURLで使えます。";
  if (!globalThis.PublicKeyCredential?.parseRequestOptionsFromJSON) return "このブラウザーはパスキーに対応していません。";
  return "";
}

// このPC自身を指すIPアドレスで開いた時に、パスキーを使えるlocalhostのURLを返す。 pyfltr: allow-comment
export function localhostUrl() {
  if (!/^127\.|^\[::1\]$/.test(location.hostname)) return "";
  const url = new URL(location.href);
  url.hostname = "localhost";
  return url.href;
}

function promptError(error) {
  if (error.name === "NotAllowedError") return new Error("パスキーの確認が取り消されたか、時間切れになりました。もう一度やり直してください。");
  if (error.name === "InvalidStateError") return new Error("このパスキーは登録済みです。別の端末か保存先を選んでください。");
  return new Error(`パスキーを使えませんでした（${error.name}）。`);
}

export async function signIn(basePath) {
  const {attempt, options} = await post(`${basePath}/api/auth/login/options`, {});
  let credential;
  try {
    credential = await navigator.credentials.get({publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(options)});
  } catch (error) {
    throw promptError(error);
  }
  await post(`${basePath}/api/auth/login`, {attempt, credential: credential.toJSON()});
}

// 直前のパスキーでの確認を求められたら、確かめてからやり直す。 pyfltr: allow-comment
export async function withRecentSignIn(basePath, action) {
  try {
    return await action();
  } catch (error) {
    if (error.code !== "reauthenticate") throw error;
  }
  await signIn(basePath);
  return action();
}

export async function registerPasskey(basePath, name) {
  const {attempt, options} = await withRecentSignIn(basePath, () => post(`${basePath}/api/auth/passkeys/options`, {name}));
  let credential;
  try {
    credential = await navigator.credentials.create({publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(options)});
  } catch (error) {
    throw promptError(error);
  }
  await withRecentSignIn(basePath, () => post(`${basePath}/api/auth/passkeys`, {attempt, credential: credential.toJSON()}));
}

export async function deletePasskey(basePath, id) {
  await withRecentSignIn(basePath, () => post(`${basePath}/api/auth/passkeys/${encodeURIComponent(id)}/delete`, {}));
}

export async function signOut(basePath) {
  await post(`${basePath}/api/auth/logout`, {});
}
