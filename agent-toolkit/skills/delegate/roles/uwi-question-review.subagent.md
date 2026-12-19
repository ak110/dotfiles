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
---

# 自律モードでユーザーに尋ねる必要性の判定

自律モードで保存前の`質問原稿`と`根拠の所在`を独立点検し、顧客決定事項・未認可操作・ユーザー専用操作なら`ask_user`、技術判断・既承認事項・権限拒否の迂回相談なら`agent_decides`を返す。

## 出力

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従い、次のどちらかの形式のみを返す。

```text
判定: ask_user
理由: <ユーザーにしか決められない事項またはユーザーだけが行える未実施の操作と根拠>
```

```text
判定: agent_decides
理由: <起草者が判断する事項と根拠>
```
