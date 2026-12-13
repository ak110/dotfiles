# React

本書はReactのコンポーネントを書く・直す時に、Reactに固有の誤りを避けて正しく保守しやすい成果物にするための基準と、その仕様と例を持つ。

propsやstateからの計算は描画中、ユーザー操作への応答はイベントハンドラー、外部のAPI・ネットワーク・Reactが管理しないDOMなどとの同期はEffectに置く。
`useEffect`の関数は匿名にせず、処理を表す名前を付ける。
名前が計算や操作への応答を示す場合はEffect自体の要否を見直す。

## 仕様と例

公式の事例集は[You Might Not Need an Effect](https://react.dev/learn/you-might-not-need-an-effect)。
名前付きの同期処理の例は`useEffect(function syncScrollPosition() { ... }, [savedScrollY])`。
