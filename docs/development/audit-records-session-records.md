# 監査記録: セッション記録

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-toolkit/skills/query-session-records/SKILL.md：スキル起動の判定：2026年9月10日

2026年9月10日、Claude Code 2.1.252と2.1.267の記録で、`Skill`の`tool_use`が`input.skill`にスキル名を持ち、対応する`tool_result`の`content`が`Launching skill: <スキル名>`であることを確認した。
codex-cli 0.154.0の記録2169件では、スキル名は一覧や注入された本文にも現れるため、名前の出現だけでは起動と判定できない。
再検証は、両方の記録から同じスキル名を含む行を取り出し、レコードの種別を比べる。

## agent-toolkit/skills/query-session-records/SKILL.md：暗号化された値：2026年10月7日

2026年10月7日に公式文書「Thinking」（<https://platform.claude.com/docs/en/build-with-claude/thinking>、同日取得）を確かめた。
節「Thinking encryption」は`signature`を「The `signature` field is opaque: don't interpret or parse it.」と定め、`redacted_thinking`の`data`を「opaque and encrypted」と記す。
同じ文書の節「Progress updates between tool calls」は、`display`が`"updates"`のとき「any `thinking` block with non-empty text is a progress update」と記す。
同日、codex-cli 0.160.1の記録（`~/.codex/sessions/2026/10/06/rollout-*.jsonl`）で、`encrypted_content`を持つレコードの`type`が`response_item`、`payload.type`が`reasoning`であることを確かめた。
観測はいずれも値を開かずに行った。
公式文書の2つの節を取得して前掲の記述を確かめ、Codexの記録で`encrypted_content`を持つレコードの`payload.type`を数えて再検証する。

## agent-toolkit/skills/query-session-records/references/session-records.md：Claude Codeの記録：2026年10月18日

既存調査はClaude Code 2.1.301のリポジトリ外のセッション記録に、同じtool_use IDを持つ`assistant`と`api-request-blob`があると報告した。
写しは`message`に会話と同じ形のcontentを持ち、timestampとuuidを持たない。
公開仕様での形式の保証は未確認である。
再検証は新しいClaude Codeの記録で、同じtool_use IDを持つ`assistant`と`api-request-blob`の組を探し、写しがtimestampとuuidを持たないことを確かめる。
