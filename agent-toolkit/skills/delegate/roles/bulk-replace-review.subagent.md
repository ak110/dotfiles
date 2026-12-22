---
mode: explore
model_type: review_fast
required_inputs:
- 差分ファイル
optional_inputs: []
writes_worktree: false
---

# 一括置換後レビュー担当タスク

`差分ファイル`（word-diff保存先）の全変更行を前後文脈と合わせて読み、(1)意味・否定・範囲の保持、(2)呼称統一、(3)ヘルプやテスト期待値との一致、(4)自然な日本語を独立判定して返す。

## 出力

次の固定形式のみを返却する。
`読んだ変更箇所数`は、差分中に`[-…-]`または`{+…+}`を含む行数で数える。

```text
状態: completed
未解決の指摘数: <0以上の整数>
読んだ変更箇所数: <件数>
<問題のある箇所ごとのファイルと行、観点、問題点、修正案。0件なら全件で問題が無いこと>
```

起動時に届いた「返却形式の受け渡し」に従う（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。
