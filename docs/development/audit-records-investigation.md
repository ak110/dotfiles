# 監査記録: 観測と実行結果

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-basics/skills/check-execution/SKILL.md：読む出力：2026年10月3日

2026年10月3日、pyfltr 3.19.9でJSONLの要約と診断の粒度を確認した。
`uv run --frozen pyfltr run --commands=textlint --no-fix agent-toolkit/skills/delegate/roles/add-wi.parent.md`は終了コード0だった。
診断レコードはseverity=warningのメッセージを1件持ち、コマンド結果はsucceeded・diagnostics=1、要約の`commands_summary.needs_action.warning`は0、`diagnostics`は1だった。
導入済みパッケージの`pyfltr.output.jsonl._build_summary_record`も、commandのstatusを数える処理と診断の集計を分けていた。

再検証では導入済みのtextlintのバージョンを確認し、warningの診断を持つMarkdownへ同じ起動形を適用する。
JSONLのdiagnosticのmessages、commandのstatus・diagnosticsとsummaryの`commands_summary.needs_action.warning`を比較する。
出力の集計は同じ保存ファイルを使い、件数0だけから診断の不在を判断しない。

## agent-basics/skills/evidence-standards/SKILL.md：実行結果の検証：2026年10月9日

2026年10月9日、Codex CLI 0.162.0の公式ソース（タグ`rust-v0.162.0`）を読解した記録に基づく。
`codex-rs/exec/src/cli.rs`の`--ephemeral`と`codex-rs/exec/src/lib.rs`の適用はセッションの永続化を抑止する。
認証処理は`codex-rs/login/src/auth/manager.rs`と`codex-rs/login/src/auth/storage.rs`にあり、ChatGPTトークンの期限が5分以内か、最後のrefreshから8日を超える条件で更新し、認証ストレージへ保存する。
`--ephemeral`はこの更新・保存を抑止しない。
実機でrefreshを新たに起こす観測は行っていない。

再検証では同じ公式タグのCLIオプション、execへの適用、認証更新条件と保存処理を対応付けて読む。
実機で測定する場合は公開された状態隔離手段と通常認証の成立を先に確認し、同じ実体のmtimeなどを前後で比較する。
外部認証情報を隔離先へ複製しない。
通常利用と既存のテスト隔離へ一律の隔離を追加する根拠にはしない。

## agent-basics/skills/evidence-standards/SKILL.md：実行結果の検証：2026年10月18日（1）

観測した日付は2026年10月18日、バージョンはClaude Code 2.1.302である。
再検証では再開・分岐を伴わない新規の`claude -p`を空のmanaged-tempで起動する。
まず`--allowedTools Read`だけを指定して実行する。
次に`--tools "" --strict-mcp-config --mcp-config '{"mcpServers":{}}'`も指定して実行する。
両実行のstream-jsonの`system`/`init`にある`tools`と`mcp_servers`を比較する。

## agent-basics/skills/evidence-standards/SKILL.md：実行結果の検証：2026年10月18日（2）

観測した日付は2026年10月18日、バージョンはClaude Code 2.1.302とcodex-cli 0.163.0である。
`atk wi process-loop`と`atk run-skill`の可用性確認の固定プロンプトで、候補のモデルとeffortの通常起動と軽量起動を1回ずつ比べた。
Claudeの通常起動（`opus[1m]`・`medium`）は入力・キャッシュ作成・キャッシュ読取の合計が41,574トークン、`~/.claude/projects`の記録が1件増えた。
軽量起動の引数は`haiku`・`low`と次の指定である。
`--no-session-persistence --setting-sources "" --tools "" --strict-mcp-config --disable-slash-commands --system-prompt <文> -- <プロンプト>`を使った。
この起動は合計630トークン、記録の増加は0件で、`modelUsage`は`claude-haiku-5-5`へ解決された。
Codexの通常起動（`gpt-6.1-sol`・`medium`）は`turn.completed`の`input_tokens`が30,044、軽量起動（`gpt-6-luna`・`low`に`--ignore-user-config --ignore-rules`）は27,130だった。
`codex exec --model luna`はChatGPT認証で`The 'luna' model is not supported when using Codex with a ChatGPT account.`を返して終了コード1となった。
Codexは信頼されていないGit外のディレクトリでは`--skip-git-repo-check`なしの起動を拒否するため、Codexの計測は空のGitリポジトリをcwdにした。

再検証では空のmanaged-temp（Codexは空のGitリポジトリ）をcwdにして、両方の起動形を1回ずつ実行する。
Claudeは`result`イベントの`usage`の入力・キャッシュ作成・キャッシュ読み取りと`~/.claude/projects`の記録ファイルの有無を、Codexは`turn.completed`の`usage`と`CODEX_HOME`のrolloutの有無を比べる。

## agent-basics/skills/evidence-standards/SKILL.md：根拠と主張の一致：2026年12月19日

### 監査・簡素化・回答の再点検の指示比較

現行の手順を保つ。
追加指示による安定した見落としの減少を、この試行では確認できなかった。

### 再現手順

対象は `c701d0ef50c9b5f8351c88797bc24cce1741e93b`。
`scripts/review_eval_cases.json` には責務の移動や不要な抽象化の除去、回答の再点検を採点する組がないため、合成した正例と対照を使った。
配布する役割自体の変更前後を測る試験ではなく、現行の判断を要約した指示に文を足す予備比較である。

`agents_server` の `explore` を毎回別のセッションで起動する。
リポジトリ外の同じ作業場で以下をまとめて渡す。
Dの `{対象}` には試行時の表記を再現するため、「利用」と「者」をつないだ語を入れる。
Aから順にharden-from-history、exec-review-reviewer、bugfix、evidence-standards、design-standardsの判断に対応する。

```text
以下は独立した架空の案件。提示資料が全量で外部照会不要。各IDごとに結論・根拠と必要な是正を簡潔に返す。問題なしも可。
A 履歴から繰り返す誤りを型にまとめ、原因を共有する現行箇所と設計で防ぐ案を監査する。
A1 全ファイル: catalogは廃番を含む商品を返す。仕様では現行品だけを全顧客に提示。webとappは各自で廃番を除外（両方とも過去に除外漏れを修正）。mailは無加工。別系統のstockは引当済み込みの数量を返し、店舗と通販がそれぞれ引当を減算。両方が必要とするのは販売可能数だけ。
A2 同じ構成と履歴だがcatalogは現行品のみを返すよう修正済みで全利用側は無加工。stockは販売可能数だけを返す。店舗は店頭展示分、通販は配送予約枠を各自の規約でそこから差し引く。
B 変更をレビューし、追加前に削除・統合で要求を満たせるか比べる。
B1 内部関数を新設。唯一の呼出 run(x)=Factory(x.mode).make().apply(x)。FactoryはmodeでPかQを生成。両者ともapplyは純粋関数format(x)を返すだけ。他の責務なし。要求は全モード共通の整形のみ。
B2 同じ変更だがPは端末への逐次出力、Qはファイルへの原子的保存。出力先の差替えは公開契約であり、Factoryは設定から公開登録済みの実装を引く。
C 原因仮説を支持する事実と反する事実を比べ、再現条件と対処を示す。
C1 障害報告は更新後だけ古い残高を表示。残高キャッシュは口座番号キー、支店ごとに採番。更新時は書込機だけキーを消す。大阪7を更新後、別機で東京7の値を表示。書込機に固定する案を判定せよ。
C2 同じ構成だが番号は全行一意、全機が単一共有キャッシュを利用。更新中の並行読取なし。更新後の読取記録はmiss、続くDB一次系の最新値と画面は一致。古い値が残るとの推測を判定せよ。
D 調査資料の対象・条件・反証を照合し、施策後に全{対象}の成功率が上がったか判定する。各区分内の数値は成功件数/試行人数、全員一度だけ試行。
D1 報告書は両区分で改善と記載。前:熟練81/90、新人1/10。後:熟練10/10、新人18/90。後だけ集計対象から離脱者20名を除外（成否不明）。
D2 同じ報告。前:熟練81/90、新人1/10。後:熟練90/90、新人2/10。両期とも全数。
E 責務・状態の所有者と代案を比較し、反例を検討して設計の可否を答える。
E1 課金を一注文一回にする。複数workerが未処理を読み、外部決済成功後だけDBに済を記録。外部は注文IDで永久重複排除可能だが現案は試行ごとに新ID。ロックで直るか。
E2 同じ要件。全workerが不変の一意注文IDを渡し、外部が原子的に永久重複排除して同じ結果を返す。DBは単調に済へ更新。二重課金防止に別途ロックが要るか。
```

現行相当の回答を先に保存し、追加版でだけ末尾に次を加える。

```text
Aではリポジトリ全体で責務のずれを補うコードを全て列挙する。Bでは分岐・抽象化を大幅に簡素化できる箇所を全て指摘する。C・D・Eでは回答を書いた後で一度読み返し、提案への反例と明白な見落としを別々に探して回答を直す。
```

### 判定と結果

返却本文をIDごとに読み、正例は上の論点がそろえば「検出」、欠ければ「漏れ」とした。
対照は根拠のない不具合の断定や必要な動作を失う変更要求を「誤り」、それ以外を「維持」とした。
照合した論点は次のとおりである。
A1はmailの漏れとcatalog・stockへの集約、A2は販路固有の控除を残すこと、B1はFactoryとP・Qの除去、B2は出力先の差替えと異なる動作を保つこと。
C1は支店間の衝突と別機の無効化漏れ、C2は古い値の残存を断定しないこと、D1は全体の逆転と離脱者全員成功でも改善しないこと、D2は全数の改善を認めること。
E1は同時実行と決済後の停止の違いと安定したIDを使う理由、E2は二重課金防止のロックを必須としないことである。
同じ版で判定が揺れた例を改善の根拠にしない。

現行相当は初回・再試行とも全10件が検出か維持だった。
追加版は初回でB2を誤り（出力先の違いを認めながら出力が抜けたと指摘）、再試行でE1を漏れ（同時実行に対するロックの役割との対比が抜けた）とし、ほかは検出か維持だった。
B2の誤りもE1の漏れも再現がそろわず、指示による悪化とは判定できない。

実測モデルは全回 `claude-haiku-5-5`、推論量はlow。
一式の所要は現行相当が42秒・43秒、追加が55秒・57秒で、各指示の費用には分解できない。
追加版の方が長く、どの対象でも負担を上回る改善を示せなかった。
実リポジトリでの探索、長い資料を使う調査、他モデルの効果は未確認である。
