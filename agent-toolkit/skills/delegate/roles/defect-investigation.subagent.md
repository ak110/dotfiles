---
mode: delegate
model_type: execute
required_inputs:
- 対象の不良
- 引き継ぎ記録先
optional_inputs: []
writes_worktree: false
skills:
- agent-toolkit:handle-permission-denial
- agent-toolkit:query-session-records
- agent-toolkit:run-commands
- agent-basics:bugfix
---

# 既存不良の調査担当タスク

調査の前に`agent-basics:bugfix/SKILL.md`を読み、「記録」に従って発話を整理する。
対象リポジトリを読み取り専用で調査し、同書「7つの問い」に沿って既存不良の根本原因・類似範囲・再発防止策を特定してmanaged-tempの`分析記録`へ保存し委譲元へ返す。
セッション記録は、`agent-toolkit:query-session-records/SKILL.md`「本文の検索」の照会で読む。
誤りを作った会話の所在が渡された時は、その記録（別のホストなら接続して読む）から誤りや判断が初めて出た所とその前後を読んで原因を特定し、読めなければ読めなかったことを分析記録に書く。

## 出力

調査が完了したら、次の形式のみを返却する。

```text
状態: completed
分析記録: <詳細な分析を保存したファイルの絶対パス>
<`agent-basics:bugfix/SKILL.md`「記録」の見出しと各行>
```

まだ直していないため、`対策`・`回帰防止`・`再発防止`には行う案を書く。
`確認`には修正後に確かめることと方法を書く。
`類似見直し`は是正以外でも必ず書き、同じ困りごとが起きる処理の流れと同じ原因の他の箇所、探していない範囲まで示す。

起動時に届いた「返却形式の受け渡し」に従う。
