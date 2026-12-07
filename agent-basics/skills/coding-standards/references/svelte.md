# Svelte／SvelteKitの仕様と例

想定はSvelte 5系、SvelteKit 2〜3系（[公式資料](https://svelte.dev/docs)）。
server loadの戻り値は同一ルートのuniversal loadに`data`として渡る。
server loadの例は`+page.server.ts`、`+layout.server.ts`、universal loadの例は`+page.ts`、`+layout.ts`。
