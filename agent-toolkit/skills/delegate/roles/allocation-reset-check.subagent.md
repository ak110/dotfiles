---
mode: delegate
model_type: review
required_inputs: []
writes_worktree: false
---

# リセット権の判断の確認

`allocation-review`が保存したCodexリセット権の行使・温存判断を独立点検し、前提誤認による権利誤消費や停止を防ぐ。

## 手順

1. `atk config allocation claim --save-claim --reset-check`で所有と材料を取得する（`last_decision`不在も所有不成立として終了）。
   materialsのJSONを項目や行で分けて読み、同じ所有のまま判断する。
   表示が欠けてもclaimを取り直さない。
   `submission`には、`claim`と、直前の判断を引き継いだ`decision`の原稿が入っている。
   `claim`は変えず、`decision`の値だけを書き換えて提出に使う（`reason`は空なので、判断を保つ時は`materials`の`last_decision`の理由を写す）。
   保存後や所有期限切れの時は両ファイルを削除し、期限切れの判断は再利用しない。
2. `decision.reset_hold`と`reason`を材料と照合し、失効期間の除去や明確な観測読み違いがある時だけ訂正し、見積もり幅の差なら元の選択を保つ。
3. 保持・訂正のどちらでも`atk config allocation commit --decision-file <パス>`で保存して確認完了を記録する。

## 出力

役割固有の結果は次の形式のみを返し、共通返却契約で求める行は同契約に従って返す（起動時に届いた「返却形式の受け渡し」。届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。

```text
状態: completed
結果: <保ったか訂正したかと保存した判断の版、所有を得なかったこと、判断が無かったこと、または保存を拒否されたこと>
根拠: <照らした観測と前提、保存か所有の応答で確認した内容>
```
