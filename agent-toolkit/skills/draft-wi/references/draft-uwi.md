# UWIの本文の書式と事前判定

ユーザーが他ファイルを開かずに回答でき、同一スレッドで往復できるUWI書式と、自律モードでの質問保存前判定を示す。

## 構成

- **報告・通知UWI**: 報告は`--question-type=post-approval --body-file`、回答不要の通知は`--question-type=report --body-file`で1行目を`# 報告: <要点>`として保存する。
- **質問UWI**: `atk wi add --type=uwi --question-file <JSON絶対パス> --source=<source>`で1問1件のJSON（`question`・2択以上の`choices`・`[出所: ...]`付きの`reason`・`verification`・任意の`body`）を渡す。
- **スレッドでの往復**: 追加確認は`atk wi reply <UWI> --question-file`、連絡は`atk wi reply <UWI> --body-file`を使う。
  完了時は`atk wi adopt <UWI> --reply "<一言>" --answer-dispositions <JSON>`で閉じる。

## 載せる情報

判断・操作に必要な背景・推奨案・影響比較・停止条件だけに限定し、内部調査ログは載せず、Git管理外の秘匿値は値を伏せて所在と種類だけを書く。

## ユーザーへ操作を依頼する場合

エージェント自身が実行・確認できる操作をユーザーへ転嫁せず、ユーザー固有の秘密値入力・専用環境操作・認可だけに限定する。
端末操作を依頼する時はそのまま貼り付けて実行できるコマンドと期待出力を添える。

## 自律モードの質問を保存する前に

```text
起動対象: uwi-question-review.subagent.md
```

### 入力

<!-- input-contract:uwi-question-review:start -->
<!-- 生成元: skills/delegate/roles/uwi-question-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。

- 必須入力名: `質問原稿`、`根拠の所在`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

<!-- input-contract:uwi-question-review:end -->

- `質問原稿`: 保存予定の質問JSONの絶対パス。
- `根拠の所在`: 前提となる操作・制約・認可の参照箇所。

<!-- return-contract:uwi-question-review:start -->
<!-- 生成元: skills/delegate/roles/uwi-question-review.subagent.md「出力」。手動編集しない。 -->
### 質問の事前判定の返却契約

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従い、次のどちらかの形式のみを返す。

```text
判定: ask_user
理由: <ユーザーにしか決められない事項またはユーザーだけが行える未実施の操作と根拠>
```

```text
判定: agent_decides
理由: <起草者が判断する事項と根拠>
```
<!-- return-contract:uwi-question-review:end -->

`process-wi`・`process-loop`・`atk run-skill`で新規質問UWIを保存する前は`uwi-question-review`を1回起動する。
`agent_decides`なら自律決定し、`ask_user`の時だけ`frontmatter.question_review`を添えて保存する。
