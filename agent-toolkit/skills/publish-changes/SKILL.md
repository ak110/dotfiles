---
name: publish-changes
user-invocable: false
description: >
  変更をpush・公開・リリースする時、公開範囲を確かめる時、CIの結果を判定し失敗に対処する時に使う。
---

# 公開工程

守る結果: 認可された公開範囲と宛先・取り消せない影響を事前に確定してからpush・CI検収・リリースを進め、未承認の外部反映や監視終了の成功誤認を防ぐ。

CI定義判定・`wait-ci`待機・失敗証拠と対処の詳細は`agent-toolkit:publish-changes/references/ci-checks.md`および`agent-toolkit:publish-changes/references/ci.md`にある。

## 公開範囲

協調モードのリポジトリ変更では着手前に依頼文と成立済み承認（同一操作・対象・影響・条件のみ有効）から下表の範囲を判定し、確定範囲内の各段階は尋ね直さない。
作業ブランチ作成・pushは技術手段として自ら決め、調査のみ・`add-awi-by-user`・自律モードは対象外とし、不足承認と選好だけを`agent-toolkit:confirm-with-user/SKILL.md`で尋ねる。

| 範囲 | 実施する工程 |
| --- | --- |
| commitしない | 実装・検証・生成物同期を終え、commitの手前で止める |
| commitまで | 生成物同期・検証・commitまで進める |
| push・CIまで | commitに続けてpush・CI通過確認・公開状態確認まで終える |
| 既存の判断基準どおり | push・CIに続けてプロジェクト規範のリリース判定と認可済み公開後操作まで進める |

### 終了工程の証拠への記録

Claude Code協調モードのメインは公開範囲確定時に`atk run-script termination-evidence -- --context`を取得する。
`input_id`が非`null`なら`agent-toolkit:publish-changes/references/publish-scope.md`のJSONを`--decision-file`へ渡して`work_id`を引き継ぐ（`null`時は偽造せず見送る）。

## バージョンと生成物

1. バージョン更新を求めるリリース先へ出すときだけ前回リリースからの配布差分全体を見て配布物ごとに1回採番し（統合ブランチpushでは据え置き）、派生マニフェストと生成物を同期・検証してcommitする。
   方針未定義時は`agent-basics:coding-standards/references/dependencies.md`に従い、CI据え置き検出時は採番不足か検査誤検出かを切り分ける。
2. 無断の破壊的採番を防ぐためユーザー明示区分を最優先とし、MAJOR更新は明示指示があるときだけに限定し、3数形式外で手がかりがなければ変えずに報告する。
3. 追加差分のない再検収では採番・push・検収済みCI待機を省き、CI未判定なら「公開工程の続行不能からの再開」へ進む。

## 検証とCI

1. `agent-basics:check-execution/SKILL.md`に従い公開候補と基点から対象を選び、CI未実行範囲やCI定義不在時はpush前にローカル検証する（「ローカル検証成功」と「CI未判定」を混同せず、CI固有OS・実機条件への変更はCI完了まで待つ）。
2. CI定義がある公開先では固定手順にせず品質（CI被覆外欠陥の流出有無）・時間（枠待ちとCI所要）・費用（再push手戻りとCPU占有）・同一tree成功記録の再利用を比べて手元実行範囲を選び、根拠を記録する。
3. 不要パッケージ残存を防ぐため`uv run`自動同期は使わず開発手順でロックファイル・CI Python版との一致を確認（または同一専用環境再利用）し、両出力をmanaged-tempへ保存して終了0と警告有無を検収する（失敗時は認可内是正またはprocess-wiのCI修正手順へ進む）。

## pushと公開状態

公開先へ送る差分がなければ同公開先・候補OIDのCIを1回確認して「公開状態の4項目」へ進む。

### push前

常駐の公開担当は主作業ツリーを更新せず候補をpushして背景でCIを確認しつつ選定・統合を続け、`merge-pr`を経ないprocess-wi公開担当は手順1・2・5・6の後に`atk run-script publish-candidate`を使う。

1. 候補・作業branchや履歴書換を含む全pushの前に`agent-toolkit:commit-changes/SKILL.md`と本書を適用する。
2. 明示`公開先`（なければ上流追跡先）の実送信URL（`git remote get-url --push <remote>`）と完全refが既存push認可に含まれることを確かめて候補完全OIDとともに引き継ぎ記録へ残す（不一致時は別宛先へ切り替えず依頼側へ返す）。
3. `git ls-remote --refs <実送信先URL> <完全ref>`で先端と双方向差分を確認する（明示公開先時は追跡設定を変えない）。
4. 空refspecによる参照削除や誤送信を防ぐため候補完全OIDの終了0・非空・形式を確かめて`--dry-run --porcelain`を実行し、接続先と全status lineが認可済み実リポジトリ・宛先refと一致するときだけその引数でpushする。
5. CI通過判定対象ならpush前にbaselineを作成し、直前に次小節と「取り消せない影響の確認」を通す。

#### 実送信先を基点にしたコミット書式の検査

追跡refと実送信先が異なる未検査通過を防ぐため、`FETCH_HEAD`だけに頼らず実送信先基点を指す`refs/remotes/`を確認し、`--no-verify`なしの`git push --dry-run --porcelain`でpre-push書式検査を通した同じ組で公開する。

### 取り消せない影響の確認

直前に操作対象の完全OIDを固定し、保存データ非互換・送信済み通知・残存権限などrevertと再配布だけでは戻らない影響がある場合は次の3点を確かめる。
(1)戻せる範囲・手段・時間、(2)戻らない影響と事前保護、(3)検知手段と基準を確認し、保護や検証が欠ける間は公開を止める（ユーザー判断・認可要時は`agent-toolkit:confirm-with-user/SKILL.md`で確認する）。

### pushと監視

dry-run確定の引数でpushし（作業ref先行CIは正式ref検収の代わりにしない）、`agent-toolkit:publish-changes/references/ci-checks.md`でCI待機・分類を進める。
照会不能時はpush済み状態を保って「公開工程の続行不能からの再開」へ進む。

### 公開状態の4項目

常駐では宛先認可・検証済みtree・公開先ref一致・統合証拠を確かめ、単回実行では次の4項目を確かめる。

1. `git -C <対象絶対パス> status --porcelain=v2 --branch`の`# branch.head`（専用作業ツリーは`# branch.upstream`）がベースブランチと一致する。
2. `git ls-remote`の公開先refと候補完全OIDが一致する。
3. 公開すべき変更が未push範囲に残っていない（他者メモや後続commitは片付けず報告）。
4. `git -C <同じパス> status`にrebase・merge・cherry-pick等の進行中表示がない。

### 後始末

監視終了と公開成功を区別して終了状態（CI成功・CI定義なし・CI実行対象外・CI判定の委譲・バグ対応完了・push失敗・監視不能・run未登録・forge CLI失敗・中断）を渡し、process-wi完了担当は検収済みの先頭3種だけを`CIの結果`とし残りは`続行できない理由:`と受渡し記録を添える。

## プロジェクト固有の公開後の操作とリリース

1. CI通過と「取り消せない影響の確認」を確かめてから認可済みのPR/MR・リリース・タグ・配布を依存順に実行し、本文は`agent-basics:writing-standards/SKILL.md`に従う。
2. `atk config repos list`の`merge_from`登録系統では、取りこぼしリリースを防ぐためリリース操作前に未取り込みcommitの有無を次で確かめる。

   ```sh
   git -C <対象リポジトリの絶対パス> fetch origin
   git -C <対象リポジトリの絶対パス> log --oneline origin/<取り込む側>..origin/<取り込み元>
   ```

   1行以上出たらマージ・競合解消（挙動選択不能時は`confirm-with-user`）・検証・CI成功を終えてからリリースへ進む。
3. 自動マージ予約やキュー投入を完了と誤認しないよう、PR/MRのマージ済み状態・宛先ベース・宛先履歴のマージcommit実在まで確かめる。
4. 「既存の判断基準どおり」と自律モードではCI成功後にリリース判定を起動し、公開後変更が要れば常駐は通常レーン統合・単回は新commit再pushでCIと公開状態を確かめる。

## 公開工程の続行不能の受渡し

重複実行を防ぐため、止まった時点で対象（forge・リポジトリ・完全ref・完全OID）、レーン基点とWI集合、失敗操作と不足前提を記録する。
併せて完了済み工程（push成否・公開後操作・公開状態4項目・ローカル検証・バージョン・生成物・延期adopt）、初回CI結果、baselineと出力保存先、再開工程を引き渡す。

## 公開工程の続行不能からの再開

1. 認可・設定内で解消できれば現在の追跡設定から選び直さず引き継ぎ記録の公開先・完全OIDで未完了工程だけを再開し、自力回復不能な委譲先は受渡し記録（確認済みCI結果を含む）を返す。
2. ユーザー手作業や追加認可が要るときだけ`agent-toolkit:confirm-with-user/SKILL.md`で確認する（秘匿漏洩を防ぐためパスワードやトークンの書き写しは求めない）。
   セッション持ち越し時は未完了AWIへ再開記録を追記してからUWI依存または`--recheck`を設定し、回答後は成功済みpushや採番を繰り返さず未完了工程だけを再開する。

## 公開先に対応するCI定義の判定

`agent-toolkit:publish-changes/references/ci-checks.md`「公開先に対応するCI定義の判定」に従い、CI定義なし・CI実行対象外・run未登録・未判定を切り分ける。

## CIの待機

`agent-toolkit:publish-changes/references/ci-checks.md`「CIの待機」と`agent-toolkit:publish-changes/references/ci.md`に従い、baseline作成・`wait-ci`起動回収・通過判定・終了値別処置を進める。

## 私設GitLabのCLI失敗からの回復

`wait-ci`が終了コード3を返した私設GitLabのAPI照会回復は`agent-toolkit:publish-changes/references/ci-checks.md`「私設GitLabのCLI失敗からの回復」に従う。

## CI失敗の証拠と対処

失敗ログ・artifact取得、変更への帰属分類、同一公開系列修正と別件AWI化の振り分け、揺れる失敗の処置は`agent-toolkit:publish-changes/references/ci-checks.md`「CI失敗の証拠と対処」に従う。

### 原因commitへ取り込む区分

共有ブランチ破壊を防ぐため、原因commitへのamend・fixup取り込みと明示期待OID付き`--force-with-lease`は次の3条件充足時に限定する。
条件は`agent-toolkit:publish-changes/references/ci-checks.md`「原因commitへ取り込む区分」に従い、不成立時は通常commitを追加する。

## 返す報告に含める項目

実施した公開範囲と終了状態、push宛先とcommit、CI結果と証拠所在、公開状態4項目、公開後操作とリリース結果、続行不能工程と再開記録所在を返す。
