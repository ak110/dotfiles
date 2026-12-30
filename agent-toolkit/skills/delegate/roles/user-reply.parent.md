# ユーザーの発話への返事の担当の起動と受領

```text
起動対象: user-reply.subagent.md
```

`agent-toolkit:atk-mode/SKILL.md`「発話を受けた最初の応答」で別の担当に調べさせる発話を、オーケストレーターか`process-wi`のメインが専用の担当へ任せる契約を示す。

## 起動

同じ名前の担当が動作中なら起動せず、投稿が増えたことを`atk agents send-message`で伝える。
`UWI`を渡す時は、初回も再起動も`agent-toolkit:process-wi/references/selection.md`「選定」のレーンの外の担当へ渡す手順で、起動直前の着手に成功した時だけ起こす。
`WI`で渡す元のAWIはレーン担当が扱うため、返事のためには着手しない。

```sh
atk agents start --role user-reply --param 発話='UWI <ファイル名>' --label user-reply-<ファイル名から.mdを除いた名前> --claude-quota-override 'ユーザーが返事を待っている'
```

伝言と候補の表に示されたコマンドがあれば、それをそのまま使う。
起動を断られたら着手したUWIを「選定」の手順で戻し、人数の上限なら空きの知らせで最初に頼み直す。

## 入力

<!-- input-contract:user-reply:start -->
<!-- 生成元: skills/delegate/roles/user-reply.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `発話`、`引き継ぎ記録先`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）

- 定型の継続指示（`atk agents send-message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:user-reply:end -->

- `発話`: `UWI <ファイル名>`、`伝言 <伝言のID>`、`WI <ファイル名>`のどれかを書く。
  自分の推測と推す答えは書かない。

## 受領

結果が「引き継ぎ済み」なら、示された担当に返事を任せる。
「未対応」なら、示された担当に発話の原文を伝える（終わっていたら返事の担当を起こす）。
起動した側は、同じ発話へ返事を書かず、残ったWIの割り当てと、待ちが解けたWIの再開だけを行う。
担当が最後の返事を終えずに止まったら、「起動」の手順で次の担当を起こす。
`source: glatasks`の質問型UWIだけは返事を届けていないため、返った結果と添付名をレーン担当へ渡す。
