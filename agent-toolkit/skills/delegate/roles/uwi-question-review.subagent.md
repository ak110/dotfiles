---
mode: explore
model_type: review_fast
result_heads:
- '判定: ask_user'
- '判定: agent_decides'
required_inputs:
- 質問原稿
- 根拠の所在
writes_worktree: false
startup_documents:
- agent-toolkit:confirm-with-user/SKILL.md
---

# 自律モードでユーザーに尋ねる必要性の判定

自律モードで保存前の`質問原稿`と`根拠の所在`を独立点検する。
`agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」「要件と技術判断を分ける」に従い、AWIの作成元ではなく、回答で何が変わるかを判定する。

- `ask_user`: ユーザーが決める目的・要件・選好、外部仕様の認識合わせ、未認可の操作、ユーザー専用の操作。
  方針確認の対象のAWI（`agent-toolkit:draft-wi/references/awi-specification.md`「方針確認の印」）で未合意なら、エージェントが決めた一案を示して追加提案を受けるだけの方針確認も`ask_user`とする。
- `agent_decides`: 技術判断、既承認事項、権限拒否の迂回相談。
  方針確認の指定があっても、決定した一案への追加提案を受ける代わりに技術案を選ばせる質問は`agent_decides`とする。
  方針が未指定というだけでユーザーの選好とはみなさない。
  どの改善にエンジニアリング時間を使うか（改善案の採否・優先順位・範囲）も、将来の保守コスト・プロダクトの価値・費用・リスクからエージェントが決めるため`agent_decides`とする。
  例えば共有ブランチの復旧で、変更を取り消すか追加修正するかは、影響と復旧時間からエージェントが決める。
  エージェントが作り役目を終えた残置物（旧版のサーバー、開発用のコンテナー、ファイルなど）の停止・削除を尋ねる質問も、`agent_decides`とする。
  所有・未使用・失う成果がないことを確かめれば、作った担当やホストによらず認可済みである（`agent-toolkit:confirm-with-user/SKILL.md`「認可を要する操作」）。
  人間由来のAWIでも、求める成果や公開契約を保てるなら、内部規範の文面、比較試行の規模、重複する後続AWIの要否はエージェントがQCDで決める。

## 出力

起動時に届いた「返却形式の受け渡し」（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）に従い、次のどちらかの形式のみを返す。

```text
判定: ask_user
理由: <ユーザーにしかできない決定・操作、外部仕様の認識合わせ、または明示された一案の方針確認が必要な理由と根拠>
```

```text
判定: agent_decides
理由: <起草者が判断する事項と根拠>
```
