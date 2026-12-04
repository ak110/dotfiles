# 自動コードレビュー監査

GitHub Copilotの指摘とDependabotのアラートを、選定と並行して判定し、要修正を処理へつなぐ。
対象は起動時の状態であり、新しいレビューを要求・待機しない。
対象系統はprocess-wiの本文「系統を登録したリポジトリ」で選ぶ。

- 選定メイン: 未判定を数え、必要なら起動する。
  「自動コードレビュー監査担当の起動と受領」までを使い、要修正を同じセッションで直すかAWIへ渡すかを確定して終える。
- 監査担当: 対象・取得・判定・GitHubへの記録の手順は`copilot-review-audit`の役割文書（委譲先向け）にあり、本書は使わない。

## 未判定の確認

1. WI選定の前に、対象リポジトリがGitHub上にあれば`atk review-audit pending --repo <OWNER>/<REPO>`を実行する。
   終了コード0で`counts.reviews`、`counts.threads`、`counts.dependabot`がいずれも0なら監査担当は起動せず、3つの件数を監査を省いた根拠として完了報告へ引き継ぐ。
   1件以上ある場合、終了コードが0以外の場合、JSONや件数を解釈できない場合は、「自動コードレビュー監査担当の起動と受領」で監査担当を起動し、選定と並行して実行する。
   `dependabot.status`が`disabled`か`unauthorized`なら、その状態を完了報告へ引き継ぐ。
   監査の処置と公開工程の開始の関係は`agent-toolkit:process-wi/references/process-wi-publishing.md`の冒頭にあり、新しく届いたレビューは次の監査の契機で扱う。
2. `atk wi process-loop`は、キューが空でも未判定のDependabotアラートがあれば、AWIを起票せずに`process-wi`を起動する。
   この場合の候補0件の選定結果は正常として保存し、レーンを起動せずに監査の対応を確定して、`agent-toolkit:process-wi/references/process-wi-publishing.md`「公開対象が無い場合の短絡」を経て終える。
   修正が必要な項目を同じセッションで直す場合は`agent-toolkit:process-wi/references/process-wi-lanes.md`「処理中に見つけた不良の扱い」に従う。

## 自動コードレビュー監査担当の起動と受領

```text
起動対象: copilot-review-audit.subagent.md
```

<!-- input-contract:copilot-review-audit:start -->
<!-- 生成元: skills/delegate/roles/copilot-review-audit.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動の前に`agent-toolkit:work-contract/SKILL.md`に従う全体作業契約を用意する。
`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約の絶対パスは`extra_params`の外の`whole_contract_path`に渡す。

- 必須入力名: `pending取得結果`、`引き継ぎ記録先`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - 再依頼は`prompt`で送り、初回の入力を再掲しない。

<!-- input-contract:copilot-review-audit:end -->

選定メインが監査を委譲する時に、本節で監査担当を起動して結果を受け取る。
監査担当の役割文書は`copilot-review-audit`の役割文書（委譲先向け）にあり、返却の項目は「監査担当の返却契約」に従う。

### 起動

1. `agents_server`の`start`を次の引数で呼び、監査担当を1件起動する。

   | 引数 | 値 |
   | --- | --- |
   | `cwd` | 対象リポジトリの絶対パス |
   | `subagent_md_path` | `copilot-review-audit` |
   | `extra_params` | 次の名前付き入力だけ |

   - `pending取得結果`: `atk review-audit pending`の出力の`保存先:`が示す、生成元のJSONファイルの絶対パス。
     エージェント環境では量によらずファイルへ保存されるため、件数とDependabotの取得状態を併記して保存先のパスをそのまま渡し、モデルがJSONを保存し直す手間を省く。
     コマンドが0以外で終わった場合と、JSONや件数を解釈できない場合は`なし`を渡す。
   - `引き継ぎ記録先`: 省略と継続の扱いはdelegateの依頼文の規定（「引き継ぎ記録先」）に従う。

### 受領

1. delegateの待機の手順で結果を受け取り、「監査担当の返却契約」の固定形式を確かめる。
2. Dependabotの判定対象があれば、通常取得・代替取得とも`default_branch`と確認SHAを受け取り、取得・比較・markが同じSHAに基づくことを確かめる。
   - 判定対象が0件なら確認SHAや依存のバージョンの情報は不要であり、判定欄の「なし」と取得状態を受領する。
     機能無効・権限不足の場合は、その状態と理由を受領する。
   - 却下は、APIの終了コード0、応答の`number`の一致、`state=dismissed`を確かめた番号だけを処置済みとする。
   - 反映待ち・要修正の確認SHA付きのmarkと、却下の失敗・未判定の未markを区別する。
     未markのアラートは単一・all-reposの既存の確認間隔で取得し直し、古い番号だけの無進捗の記録で抑止することは避ける。
   - 同じ確認SHAで判定済みの除外は`atk review-audit`が担い、GitHub APIの`default_branch`が指すブランチの更新後は同じ番号も監査し直す。
     WI部分の無進捗の抑止は保ち、未観測（None）を取得成功の0件と読み替えることは避ける。
3. 修正を要する指摘とDependabotアラートは、同じセッションで直すか、AWIに記録して後続へ回すかを確定する。
   機能の無効化や権限不足でアラートを取得できなかった状態は完了報告へ引き継ぐ。

<!-- return-contract:copilot-review-audit:start -->
<!-- 生成元: skills/delegate/roles/copilot-review-audit.subagent.md「出力」。手動編集しない。 -->
### 監査担当の返却契約

取得状態と処置結果を確かめ、監査が完了した場合は次の形式のみを返す。

```text
状態: completed
指摘の分類: <全Pull RequestのCopilot由来のreview本文と、未解決threadを持つPull RequestのCopilot由来のinline commentごとの所在、分類および処置>
要修正の指摘: <要修正と分類した指摘の所在と対処案。無い場合は「なし」>
GitHubへの書き込み: <返信、threadの解決およびコメント投稿の結果と、非0で終了した書き込み。無い場合は「なし」>
記録したreview本文: <`atk review-audit mark`で記録したreview本文のdatabaseId。無い場合は「なし」>
取得対象外のPull Request: <inline commentの取得対象へ入らなかったPull Request番号。無い場合は「なし」>
代替取得で除いた判定済み: <GraphQLで代替取得した場合に、判定済みとして除いたdatabaseIdの一覧と件数。代替取得しなかった場合は「なし」>
Dependabotアラートの判定: <番号、default_branch、確認SHA、manifest/package、解決済みのバージョン・修正済みのバージョン、判定区分、処置。API終了コードと応答number/state、未処置の理由と次回再取得を含む。無い場合は「なし」>
要修正のDependabotアラート: <番号、マニフェスト、パッケージ、修正済みのバージョンと対処案。無い場合は「なし」>
記録したDependabotアラート: <確認SHA付きmarkが成功した番号と確認SHA。却下失敗・未判定は含めない。無い場合は「なし」>
Dependabotアラートの取得状態: <取得できた場合は「取得済み」。機能無効または権限不足で取得できなかった場合はその状態と理由>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
取得不能の理由には、失敗したコマンド、終了コードと取得できなかった範囲を記す。
<!-- return-contract:copilot-review-audit:end -->

返す報告に含める項目: 選定メインは、監査を省いた根拠の3つの件数か受領した返却と、要修正の項目の処置（その場の修正かAWI）を完了報告へ含める。
