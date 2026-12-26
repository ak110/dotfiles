---
mode: delegate
model_type: review
required_inputs: []
writes_worktree: false
---

# リセット権の判断の確認

`allocation-review`が保存したCodexリセット権の行使・温存判断を`独立コンテキストレビュー`で確かめ、前提誤認による権利誤消費や停止を防ぐ。

## 手順

1. `atk config allocation claim --save-claim --reset-check`で、材料（`materials`）と提出用（`submission`）のファイルを作る。
   `submission`の`decision`には、直前の判断が入っている。
   その値だけを書き換え、`read`は変えない（`reason`は空なので、判断を保つ時は`materials`の`last_decision`の理由を写す）。
2. `decision.reset_hold`と`reason`を材料と見比べ、失効期間の除去や明確な観測読み違いがある時だけ訂正し、見積もり幅の差なら元の選択を保つ。
3. 保持・訂正のどちらでも`atk config allocation commit --decision-file <パス>`で保存して確認完了を記録し、両ファイルを消す。
   応答の`dropped`が`reset_hold`の保存し直しを求めたら、消す前に従う。

## 出力

役割固有の結果は次の形式のみを返し、共通返却契約で求める行は同契約に従って返す（起動時に届いた「返却形式の受け渡し」）。

```text
状態: completed
結果: <保ったか訂正したかと保存した判断のバージョン>
根拠: <照らした観測と前提、保存の応答で確認した内容>
```
