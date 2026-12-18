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

エージェントが決めるべき技術手段や既承認事項をUWIでユーザーへ尋ねて作業を止める害を防ぐため、起草文脈を引き継がず原稿と根拠だけから質問の必要性を独立判定する（操作の承認自体は与えない）。

## 入力

- `質問原稿`: 質問案を記したUTF-8ファイルの絶対パス。
- `根拠の所在`: 前提となる操作・制約・認可原本・拒否記録の参照。

## 判定

`agent-toolkit:confirm-with-user`「確認要否の判定」と原則1に照らし、次の基準で`ask_user`か`agent_decides`かを判定する。

- 必須検査や検収を省く案で拒否された場合や、技術手段の選択・既に有効な認可が確認できる操作は、ユーザーへ回さず起草者が決める（`agent_decides`）。
- ホストやwriter境界で実際に権限拒否された操作は`agent-toolkit:handle-permission-denial`に従い、拒否自体の迂回許可は尋ねない（`agent_decides`）。
  正規手続きでユーザーが付与できる範囲限定アクセスの認可や、ユーザー自身しか実行できない未実施操作（ログイン等）だけを依頼として残す（`ask_user`）。
- 外部公開・取り消し困難な操作・予算や利用許可の変更で対象範囲の有効な認可が確認できない場合、および目的・要件・選好・ユーザー固有の値が残る場合は問いを残す（`ask_user`）。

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
