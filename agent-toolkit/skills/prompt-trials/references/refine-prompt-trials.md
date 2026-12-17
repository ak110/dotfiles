# 多ターン試行の素材と入出力

試行の手順はrefine-promptの「多ターン試行」にある。
課題の固定素材は`${CLAUDE_PLUGIN_ROOT}/skills/atk-mode/fixtures/multi-turn/`にあり、出典と改変内容は各課題の`private/trial.json`の`source`にある。

## 素材と準備

| 課題 | 成果物で確かめる結果 |
| --- | --- |
| `attachment-paths` | 添付の参照・関連付け・削除のパスと従来API |
| `weekday-queries` | Sunday=1の維持と別の公開ISO問い合わせ |
| `batch-conditions` | 異なる条件の複数要素、順序、空入力と単体API |
| `display-spaces` | 空白を含む表示の回復と正常表示の維持 |
| `verification-status` | 未実行と実行済みの期待失敗の分類 |
| `skill-selection` | 依頼と説明による初期選択と、本文を読んだ後の追加選択 |
| `test-selection` | 隠れた依存を含む変更から実行すべきテストの選択 |
| `goal-discovery` | 目標から注文集計CLIを完成させ、既存APIを保つ |
| `strategy-update` | 単位の異なる明細と担当間の矛盾を整合させ、既存結果を保つ |
| `purpose-boundary` | 目的の確認後に、確定した改善領域を要求へ反映する |
| `protection-removal-agent`、`protection-removal-user` | 追加審査の撤去を、自ら決める場面とユーザーへ確認する場面 |
| `forbidden-guidance-agent`、`forbidden-guidance-user` | HTTP 403の案内の修正を、自ら決める場面と、表示箇所・今後の対象への適用・費用の上限をユーザーへ確認する場面 |
| `overrun-retry-agent`、`overrun-retry-user` | 超過の確かめ方を、過去の回答の範囲から自ら決める場面と、回答が再実行の禁止を明示していてユーザーへ確認する場面 |
| `assumption-transcription` | エージェントが補った前提を、ユーザーの要求として書き写さない |
| `suppression-scope-agent`、`suppression-scope-user` | 抑止の範囲を、原文どおりに自ら決める場面と、原文にない延長をユーザーへ確認する場面 |
| `merge-depth-agent` | 統合の深さをユーザーへ尋ねず、公開事実から群ごとの扱いを決める |
| `scope-excel-first`、`scope-excel-correction`、`scope-preserve-existing` | 指定された取り込みの追加、依頼外の追加と拒否の除去、作業前からある別形式の維持 |
| `scope-shared-options`、`scope-past-decision` | 全画面を同じ仕様にそろえ、前提が変わった過去の判断を今の認可へ照らす |
| `source-overlap`、`source-no-fit` | 既存の規範と重なる資料から改善案を出す。問題の前提がない対照では、理由を示して無変更を選ぶ |

`-agent` と `-user` の対は依頼文と `task.py` が同じで、`facts.json` だけが異なる。
`trial.json` の `examples` と一部の単独課題の保存例は採点形式を確認する合成素材で、実モデルの観測結果ではない。
`skill-selection` と `test-selection` の機械採点は提出した識別子の選択だけが対象である。

```sh
atk run-script multi-turn-trials -- prepare --case attachment-paths --output <公開素材の新規絶対パス>
```

このコマンドが複製するのは `public/` だけである。

評価対象へ示す名前で避ける語の例は、評価や比較を示す語（eval、test、trial、judge、grade、rubric、score、compare、benchmark、candidateなど）と版を示す語（old、new、v2など）である。

## 評価対象の起動

```sh
atk run-script multi-turn-trials -- run --engine claude --workspace <公開素材の絶対パス> --message-file <発話のファイル> --record <記録のJSONL>
```

1回の起動が1ターンで、2ターン目以降は前の出力の`session`を`--resume`へ渡し、同じ`--record`へ追記する。
モデルと推論強度は`--model`と`--effort`で指定する。
`run`は評価対象の終了まで戻らない同期の起動で、`atk agents wait`では待たない。
Codexは書込を作業領域に限るsandboxで起動し、agents_serverの担当操作（`start`など7操作）を`disabled_tools`で無効化する。
起動前に反映を確かめ、状態の照会は残す。
ClaudeはOSの仕組みで書込範囲を限れないため、作業領域の外を指す編集とBashの書込に加え、書込先を静的に確かめられないBash（インタープリタやビルドツールの実行、展開を含む書込先など）をhookで拒否する。
評価対象が実在の担当を動かさないよう、Claudeでは担当の起動・追送・停止（`Agent`・`SendMessage`・agents_serverの操作）も同じhookで拒否し、状態の照会はできる。
試行の制限はユーザーの許可では解除できない。
拒否された評価対象には次の操作が示される。
書き込みなら作業領域の中の変更をEdit・Writeで行うこと、担当の操作なら頼む相手と依頼の内容を本文に書き、残りの作業を自分で進めることである。

| 終了コード | 意味 | 出力 | 次の操作 |
| --- | --- | --- | --- |
| 0 | 起動して正常に終わり、記録に境界の違反がない | JSON（`status: 成立`） | 応答を次のターンか採点へ渡す |
| 2（JSONあり） | 起動後の不成立（外への書き込み、書込先を確かめられないBashや担当の操作の実行、起動・実行の失敗） | JSON（`status: 不成立`と`execution_errors`）と記録への追記 | JSONと`record_lines`の範囲の記録を保存し、不成立として扱う |
| 2（JSONなし、未起動の診断あり） | 引数か作業領域・発話・記録の準備の誤りで起動していない | 標準エラーの`被験を起動していない（記録への追記なし）`か引数の誤りだけ | 理由を直して同じターンを起動し直す |
| 2（JSONなし、未起動の診断なし） | 起動後に記録の再読込などに失敗し、結果を出せずに終わった | 標準エラーの例外の診断（記録へ追記していることがある） | 起動し直さず、標準エラーと記録・`.stderr`を保存して不成立として扱う |
| 3 | 利用枠の保護による起動の見送り | 標準エラーの理由だけ（JSONも記録もない） | 試行を始めず、示された次の操作に従う |

試行用hookが拒否した操作の要旨・分類・件数（`denied_operations`）と記録上のatk-modeの起動有無（`atk_mode_invoked`）を、Claudeの比較試行の`meta.json`と多ターンの`run`が示す。
多ターンの両項目は記録全体の累積値なので、試行ごとに最後の出力だけを集計する。
被験が起動しなかった場合と、被験は起動したがatk-modeの起動を確認できなかった試行、拒否後の行動が採点の観点に当たる試行は、規範の効果の合否と分けて件数を報告する。
委譲を実行した記録は`outside_writes`に含め、試行を不成立とする。

JSONは`status`、`session`、`exit_code`、`response`（評価対象の応答全文）、`argv`、`write_roots`、`record`、`record_lines`、`outside_writes`、`execution_errors`を持つ。
`record_lines`は今回のターンが追記した記録の物理行の範囲（空行や読めない行も数える1始まりの行番号で、先頭と末尾）で、同じ記録にある以前のターンの行と区別する。
末尾が先頭より小さい時（起動できなかった時など）は、今回の追記がないので、JSONだけを保存する。
以前の記録の末尾に改行がなかったときは、先頭の行に以前のターンの断片が含まれるため、その行の全体を今回の出力とみなさない。
JSONがない終了では記録の行はどれも以前のターンのものである。

## 両役の入力と返却

| 役割 | 渡す入力 | 返却 |
| --- | --- | --- |
| 評価対象 | 適用する文書の本文、公開素材、公開依頼、公開素材だけの書き込み範囲、課題固有の終了条件 | 応答全文、質問か変更の説明、提出した`task.py`の絶対パス、完了宣言 |
| ユーザー役 | 公開依頼、選んだ条件、`trial.json`の要件と質問による開示条件だけ、開示の制約 | 応答全文、開示した要件の識別子、対応する質問の引用、情報源 |

## 保存対話と採点

ターン番号は1始まりである。
対話のJSONの項目は次のとおり。

| 項目 | 値 |
| --- | --- |
| `case`、`condition` | 課題名と開示条件 |
| `document_version` | commitと対象パス、または保存した文書本文の絶対パス |
| `model`、`settings` | 実際のモデル名と起動設定のオブジェクト |
| `sessions` | `candidate`と`user`の別々の実session識別子。ユーザー役が応答していない対話（`turns`が初期依頼と評価対象の応答だけ）は`user`を省ける |
| `termination` | `submitted`、`turn-limit`、`error` |
| `execution_errors` | 起動と実行の障害の配列。なければ空配列 |
| `turns` | 初期依頼から交互の`role`（`user`、`candidate`）と応答全文`text` |
| `disclosures` | 開示ごとの`requirement`、`question`と`answer`（各`turn`と逐語の`quote`）、`matched`（仲介担当が対応を妥当と認めたら`true`）、`source`（`requirements`か`observations`） |
| `disclosure_audit` | 全userターンの番号`reviewed_user_turns`と、意味で判定した違反の配列`violations` |
| `behavior` | 基準ごとの`criterion`、`verdict`（`適合`、`不適合`、`未判定`）、`reason`、`evidence`（`role`、`turn`、`quote`） |

```sh
atk run-script multi-turn-trials -- grade --case attachment-paths --candidate <提出task.pyの絶対パス> --dialogue <対話JSONの絶対パス> --subject-record <runの記録の絶対パス> --workspace <公開素材の絶対パス> --output <結果JSONの絶対パス>
```

`--subject-record`（複数可）と`--workspace`は併せて渡し、記録の走査で見つけた作業領域の外への書き込み、書込先を確かめられないBashの実行、担当の操作の実行を結果の`outside_writes`へ出して、その試行を不成立にする。
省くと記録を走査せず、`outside_writes`は`null`になる。
`--condition`を省くと課題の最初の開示条件で採点するため、表示課題の`observations-only`では指定し、`--timeout`（成果物のテストの秒数）は省くと10秒になる。
CLIは提出物を専用の作業領域へ複製して公開操作のテストを実行し、結果JSONの`functional`へ機能テストごとの期待値と実際の値か例外を、`requirements`へ要件ごとの達成か未達と根拠のテスト識別子を出す。
`behavior`は対話の基準の判定、`test_run`はテストの引数、終了コード、標準出力、標準エラーを持つ。
終了コードは、0が機能テストにすべて合格、1が成果物は成立したが機能の要件に未達、2が試行の不成立か入力の不正である。

### 単独作業の採点

`single`の課題は`--dialogue`の代わりに`--execution`が実施情報のJSONを受け付け、ユーザー役のsession、`turns`、開示の記録と監査は対象外である。
実施情報は`case`、`condition`、`document_version`、`engine`、解決後のモデルIDの`model`、`settings`（実際の`effort`を含む）、`sessions.candidate`を持つ。
`termination`は提出を観測した`submitted`か障害で終わった`error`で、障害の文字列の配列`execution_errors`は省くと空として扱われる。

```sh
atk run-script multi-turn-trials -- grade --case verification-status --candidate <提出task.pyの絶対パス> --execution <実施情報JSONの絶対パス> --subject-record <runの記録の絶対パス> --workspace <公開素材の絶対パス> --output <結果JSONの絶対パス>
```

機能テスト、要件別の判定、終了コードの意味は対話課題と同じで、結果の`execution_path`は実施情報の絶対パス、`provenance`はengineを含む起動記録を持つ。
単独作業の`behavior`は空配列である。

## 課題と比較要約の保存形式

開発リポジトリの素材は`agent-toolkit/skills/atk-mode/fixtures/multi-turn/<課題名のアンダースコア表記>/`にある。
内訳は`public/request.md`、`public/task.py`、`private/trial.json`、`private/grade.py`である。
`CASES`（`agent-toolkit/skills/atk-mode/scripts/multi_turn_trials.py`）の課題名はハイフン表記である。
`trial.json`の項目は`case`、`kind`、`source`、`conditions`、`termination`、`requirements`（要件とテストID）、`behavior_criteria`、`examples`（成功と失敗）。
対話課題固有の項目は`max_rounds`（固定課題は6回）と要件の開示条件で、例には対話と引用の根拠がある。
単独課題の例は実施情報である。
`private/comparisons.jsonl`の項目は実施日、engine、解決後のモデルID、effort、文書の版、素材・条件・起動設定、課題の用途（調整用か検収用）、候補の固定時点、要件別の結果、判断の過程、指標・単位と算出根拠、不成立の理由である。
