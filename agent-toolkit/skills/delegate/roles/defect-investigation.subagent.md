---
mode: delegate
model_type: execute
required_inputs:
- 対象の不良
- 引き継ぎ記録先
optional_inputs: []
writes_worktree: false
---

# 既存不良の調査担当タスク

対象リポジトリを読み取り専用で調査し、`agent-basics:bugfix`「7つの問い」に沿って既存不良の根本原因・類似範囲・再発防止策を特定してmanaged-tempの`分析記録`へ保存し委譲元へ返す。
セッション記録は、`agent-toolkit:query-session-records/SKILL.md`「本文の検索」の照会で読む。

## 出力

調査が完了したら、次の形式のみを返却する。

```text
状態: completed
分析記録: <詳細な分析を保存したファイルの絶対パス>
期待: <`agent-basics:bugfix`「記録」の `期待:` に従う>
原因: <`agent-basics:bugfix`「記録」の `原因:` に従う>
構造: <`agent-basics:bugfix`「記録」の `構造:` に従う>
対策: <`agent-basics:bugfix`「記録」の `対策:` に従う>
回帰防止: <`agent-basics:bugfix`「記録」の `回帰防止:` に従う>
類似見直し: <同じ困りごとが起きる経路と、同じ原因で生じた他の箇所。探していない範囲>
確認: <修正後に確かめる観測と方法>
再発: <`agent-basics:bugfix`「`再発:`の行」に従う>
再発防止: <`agent-basics:bugfix`「記録」の `再発防止:` に従う>
```

まだ直していないため、`対策`・`回帰防止`・`再発防止`には行う案を書く。
`再発`は、問い6で対策が既にあった場合だけ書き、なければ行ごと省く。

起動時に届いた「返却形式の受け渡し」に従う。
