# React

本書に従ってReactを書く・直す・レビューする担当は、計算・操作への応答・外部との同期をそれぞれ適した場所に置き、不要なEffectや同期の誤りのない画面を保つ。

propsやstateからの計算は描画中、ユーザー操作への応答はイベントハンドラー、外部のAPI・ネットワーク・Reactが管理しないDOMなどとの同期はEffectに置く。
`useEffect`の関数は匿名にせず、処理を表す名前を付ける。
名前が計算や操作への応答を示す場合はEffect自体の要否を見直す。

## 仕様と例

公式の事例集は[You Might Not Need an Effect](https://react.dev/learn/you-might-not-need-an-effect)。
名前付きの同期処理の例は`useEffect(function syncScrollPosition() { ... }, [savedScrollY])`。
