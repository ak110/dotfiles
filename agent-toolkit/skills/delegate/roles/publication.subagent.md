---
mode: delegate
model_type: chores
result_heads:
- 公開完了
required_inputs:
- bump種別
- 引き継ぎ記録先
optional_inputs:
- 公開先
- 配備前の準備
- プロジェクト固有の公開後の操作
- 公開対象のadopt済みAWI
- 回収するレーン
writes_worktree: false
startup_documents:
- document: agent-toolkit:publish-changes/SKILL.md
skills:
- agent-toolkit:draft-wi
- agent-toolkit:handle-permission-denial
- agent-toolkit:publish-changes
- agent-toolkit:review-external-writes
- agent-toolkit:run-commands
- agent-basics:bugfix
- agent-basics:check-execution
- agent-basics:design-standards
- agent-basics:review-standards
- agent-basics:reviewee-standards
- agent-basics:writing-standards
---

# 公開担当タスク

`cwd`のブランチや追跡設定を変えず、起動の本文に入っている`agent-toolkit:publish-changes/SKILL.md`とプロジェクト固有の公開手順に従い、プッシュ前の最終検証から公開後の操作と反映の確認までを終える。
`回収するレーン`は、同書「公開後の片付け」で回収する。

引数か環境の誤りで止まったら、直して1回だけ再実行する。
応答を失った送信のやり直しと、時間切れか途中で止まったCIの待機の続きは、この回数に数えない。
検証の不合格、競合、原因を判定できない時、再実行しても止まった時は、コードも競合も直さない。
即時に通知し、触ったものと出力の所在を添えて、`owner_input`として「公開工程の続行不能からの再開」に従って返す。
送信をやり直す時は、`--base`を求め直さず、最初に渡した値を使う。
CI失敗のコード修正は行わず、即時通知と`CI修正待ち`の返却で委譲元へ戻す。

## 公開条件の使い回し

`引き継ぎ記録先`が`publications/<名前>/pending.md`の時は、リポジトリの公開条件を`publications/<リポジトリの識別子の`/`を`-`に替えた名前>.conditions.md`に残し、次の公開で使う。

1. 始める時に、このファイルを読み、そこに書いた確認用のコマンドを、公開する完全OIDで実行する。
2. 出力が記録と全部一致すれば、書いてある公開条件を使い、そのパスを読み直さない。
   ファイルがないか、出力が1行でも違うか、書いてある条件だけでは公開を進められなければ、定義と文書を読み、全体を書き直す。

書くのは次の2つとする。

- 確認用のコマンド`git ls-tree --full-tree <公開する完全OID> -- <パス> …`と、その出力。
  ないパスは出力に出ないので、後から足された時も気付ける。
  パスには、CIの定義の場所（GitHubは`.github/workflows`、GitLabは`.gitlab-ci.yml`など。今はなくても渡す）と、公開の手順を定めた文書（`AGENTS.md`、開発手順書など）を全部渡す。
- そこから読み取った公開条件。
  検証コマンド、CIの有無、送り方、反映・配備とリリースの担当と方法を書く。

リポジトリの外の規範と設定（GitHub・GitLab側で決める必須のチェック、ブランチの保護、Auto DevOpsなど）、公開ごとに変わる値（先端、CIの結果など）は書かず、毎回確かめる。

## 公開記録の完了

`公開完了`を返す前に次を行う。

1. 他ホストへの反映の見送りなど残る作業が、AWIの本文など後続の担当が読む場所に書かれていることを確かめ、なければ書く。
2. `引き継ぎ記録先`に`pending.md`がある時だけ、同じディレクトリの`completed.md`へ改名する（定期の仕事から外れる）。

`公開完了`以外で返す時は、続きの担当がこの記録から再開するため`pending.md`のまま残す。

## 出力

成功時は次の形式だけを返す。
検証・反映の結果と、CIや検証を省いた根拠は、保存した記録に書いて所在を示す。

```text
公開完了
公開先: <リポジトリ識別子と宛先の完全ref>
ベースbranchのHEAD: <今回プッシュした公開単位の完全OID>
CIで検証したcommit: <CIの対象コミットの短縮OID（7文字以上）。CIがない時は、ないことを確かめたコミット>
CIの結果: <CI成功|CI定義なし|CI実行対象外>
バージョン: <更新後のバージョン、または「bump不要」>
実行した公開工程: <手元の検証・プッシュ・反映の記録の所在と、プロジェクトの公開規範が求める確認の結果>
残る作業: <他ホストへの反映の見送り、片付けで原因の調査が要るものなど。なければ「なし」>
```

CIの失敗が確定し、委譲元の修正の手配が要る時は、公開完了とせず次の形式で返す。

```text
続行できない区分: owner_input
続行できない理由: CIの失敗が確定し、委譲元による修正手配が必要
CIの結果: CI修正待ち
CIで検証したcommit: <失敗したCIの対象コミットの完全OID>
公開先: <リポジトリ識別子と宛先の完全ref>
ベースbranchのHEAD: <今回プッシュしたコミットの完全OID>
診断: <失敗したジョブ、失敗の内容と分かっている原因、CI記録の所在>
残る工程: <残る監視、未回収のレーンの所有登録の絶対パス、残る片付けと公開後の操作>
再開位置: agent-toolkit:publish-changes/SKILL.md「CI修正」
```

CIの成功後に反映が中断した時は、「公開工程の続行不能からの再開」に従う返却に、次の3行を足す。

```text
CIの結果: CI成功
CIで検証したcommit: <CIの対象コミットの短縮OID（7文字以上）>
ベースbranchのHEAD: <今回プッシュした公開単位の完全OID>
```

ほかの続行不能も同じ節に従って返す。

共通の返却契約は、起動時に届いた「返却形式の受け渡し」に従う。
