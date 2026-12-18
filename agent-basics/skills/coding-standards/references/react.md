# React

Reactコンポーネントで不要なEffectによる再描画連鎖や状態ずれを防ぐ基準を示す（[You Might Not Need an Effect](https://react.dev/learn/you-might-not-need-an-effect)）。

- props・stateからの計算は描画中、ユーザー操作への応答はイベントハンドラー、外部API・ネットワーク・外部管理DOMとの同期は`useEffect`へ置き分ける。
- `useEffect`には匿名関数ではなく同期内容を表す関数名（例: `useEffect(function syncScrollPosition() { ... }, [savedScrollY])`）を付ける。
  名前が値の計算やイベント応答になる場合はEffectを使わず描画中計算やハンドラーへ移す。
