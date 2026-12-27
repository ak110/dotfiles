# 監査記録: 委譲の起動とコンテキスト

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-toolkit/skills/delegate/SKILL.md：会話を引き継ぐ委譲：2026年9月27日

2026年9月27日、Claude Code 2.1.283の公式資料<https://code.claude.com/docs/en/sub-agents>「Fork the current conversation」で、フォークが親の会話履歴・モデル・ツールを引き継ぐことを確認した。
Codex CLI 0.157.1の`spawn_agent`は、`fork_turns`の省略か`"all"`で全履歴を渡し、モデルとeffortの上書きを受け付けない。
再検証は両ホストの公開スキーマと公式資料で、通常起動と全履歴フォークの入力・モデルの差を比べる。

## agent-toolkit/skills/delegate/SKILL.md：実行手段：2026年12月1日

2026年12月1日、Codex CLI 0.172.0の`codex exec`で`spawn_agent`を呼ばせると、記録では`task_name`と`fork_turns`は平文、`message`は暗号文で、依頼文の平文はどこにもなかった。
`fork_turns`だけでは役割の起動と正規のフォークを区別できないため、起動前の遮断は置かない（WI `20261130-041509-001.md`）。
再検証は、フックを信頼した状態で`AGENT_TOOLKIT_HOOK_PAYLOAD_DUMP`を指定して同じ呼び出しをさせ、PreToolUseの入力に平文の`message`があるかを確かめる。

## agent-toolkit/skills/delegate/SKILL.md：候補列と設定の確認・変更：2026年12月7日

`orchestrate`・`execute`を使う役割を下位の工程のモデルへ下げる案を点検し、この時点ではいずれも変えなかった（WI `20261207-162015-001.md`）。

- `copilot-review-audit`: 過去の指摘13件の分類は`execute`・`review`・`chores`の先頭候補で全て一致し、`chores`は総トークンが約3割少なかった。
  未判定の指摘が0件で実際の監査を確かめられなかったため、維持した。
- `publication`: 失敗が`develop`全体の公開を遅らせ、隔離した試行では確かめられないため維持した。
  その後、12月16日に`chores`へ下げた（WI `20261215-191153-001.md`）。
- `atk run-skill`の呼び出し元とprocess-loopのオーケストレーター: 下げた時の品質を確かめる手段がないため維持した。

再検証は、未判定の指摘がある監査で、`model_type: chores`にした役割文書の写しを使い、返却まで完了するかと費用を比べる。
