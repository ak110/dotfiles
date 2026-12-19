# Svelte／SvelteKit

Svelte 5系・SvelteKit 2〜3系（[公式資料](https://svelte.dev/docs)）でrunesの誤用・SSR例外・クロスリクエスト情報漏洩・CSRFを防ぐ基準を示す。

## Runes・attachment・スニペット

- リアクティブ状態は`$state`、派生値は`$derived`（`$effect`での状態同期を避ける）、副作用は`$effect`、propsは`$props()`の分割代入で宣言する（`export let`と`$:`はレガシーモード専用）。
- 外部ライブラリとのDOM同期はSvelte 5.29以降では`{@attach ...}`を優先して解除関数で後始末する（`await`後の非同期読取は依存追跡外である点に注意し、5.29未満は`use:`か`$effect`を使う）。
- 同一スコープの表示断片は`{@render name()}`で描画するsnippet（暗黙`children`と名前付きスニペットを使い分け、独立状態やファイル横断はコンポーネント）にする。

## SvelteKitのload関数・SSR・セキュリティ

- DBやファイル読込はserver load（`+page.server.ts`等、同一ルートuniversal loadへ`data`で渡る）、公開情報のみのクライアント併用読込はuniversal load（`+page.ts`等）に置く。
  送信・更新はform actions、秘匿値はサーバー専用モジュール（`$lib/server`等）だけに置く。
- SSRでも実行される箇所での`window`・`document`参照は`$app/environment`の`browser`で判定し、SSRのcontext共有はhydrationちらつきを防ぐため親から子への一方向にする。
- CSRF保護を保つため`kit.csrf.trustedOrigins`への`"*"`設定（2系の`checkOrigin: false`）で無効化する場合は代替防御を置き、プロキシ下のOrigin不一致はアダプターの`ORIGIN`設定か`Sec-Fetch-Site`判定で解決する。
- XSSを防ぐため`{@html}`へ渡す値はシステム生成の静的文字列かサニタイズ済み文字列に限定し、複数ユーザー間の情報漏洩を防ぐためサーバーのモジュールスコープ・グローバル変数へのユーザーデータ保持やload関数でのグローバルストア更新は行わない。
