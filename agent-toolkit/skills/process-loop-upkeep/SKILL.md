---
name: process-loop-upkeep
user-invocable: false
description: >
  process-loopのオーケストレーターが、スーパーバイザーの`定期:`の伝言を受けた時、30分ごとの進捗点検の後に画面へ報告する時、dotfilesの公開担当の返却を検収する時、
  一次回収から漏れたレーンなどの資源を回収する時に使う。
---

# process-loopの定期の仕事と後始末

本書は`agent-toolkit:process-loop`のオーケストレーターが、レーンの進行とは別の契機で読む手順である。
dotfilesの公開担当の返却の検収は`agent-toolkit:process-loop-upkeep/references/dotfiles-publication.md`にある。
一次回収から漏れた資源の回収は`agent-toolkit:process-loop-upkeep/references/resource-recovery.md`にある。

## 定期の仕事

オーケストレーターは、作業の量によらず30分程度の間隔で自ホストの更新・CIとIssue・PR・公開待ち・キューを確かめ、更新の遅れ、CI失敗、放置されたレーン、新着の取りこぼしを残さない。
仕事を済ませたら、結果の成否によらずその仕事を記録する（取得失敗の対象は記録の後も次の期日で再び確かめる）。

### 画面への点検報告

オーケストレーターは30分ごとの進捗点検とその処置の後、そこで得た観測と判断から、ユーザー向けに1件の報告をMarkdownで書く。

ユーザーが見る結果や運用を変える判断を前回の報告から新たに自分で決めたら、先に報告のUWI（`--question-type report`）として保存する。
点検報告に書くだけではユーザーに伝わったとみなさない。
質問や認可の依頼もUWIで行い、点検報告にUWIを並べない。
小さな内部判断は書かない。

次の3つの見出しを必ずこの順で置く。
該当がなければ「なし」と書き、複数のリポジトリは見出しの下に `###` で分ける。

1. `## 次のリリース`: `atk wi process-loop snapshot`の「次のリリース」と公開計画を照合し、入る予定のWIを1行に1件ずつ書く。
   時期は確定と見込みを分け、未定なら時刻を推測せず、何を待ち、何がそろえば進むかを書く。
   取得できない場合と区別し、予定がないと確認できたら「予定なし」と書く。
2. `## 前回の報告から使えるようになったもの`: 使えるようになった機能や操作の変化を書く。
3. `## 進行中の変更`: 主なWIごとに実装・レビュー・統合・公開のどこまで進んだかと次に起きることを書く。

WIは拡張子まで含むファイル名に表題を添える。
番号の一部や説明だけで呼ばず、レーン番号やcommitのOIDを主語にしない。
全WIや全リポジトリを列挙せず、変化がなければ短く書く。
件数・利用枠・稼働の現在値は画面の集計に任せ、数字は変化や判断の説明に欠かせないものだけを書く。

例（時期は見込み）:

```md
## 次のリリース

17時の見込みです。Windowsの検証が通れば公開します。

- 20261212-192036-001.md process-loop画面を、稼働・進み具合・点検報告だけにする

## 前回の報告から使えるようになったもの

なし

## 進行中の変更

- 20261212-210652-001.md ワークアイテム画面の件数を、選定と同じ定義で「着手可能」「処理中」「冷却中」「依存待ち」に分けて示す
  実装を終え、次は画面のレビューです。
```

本文をUTF-8のファイルに保存し、`atk wi process-loop judgment report --checked-at <点検時刻> --file <本文の絶対パス>`で記録する。
点検で確認した時差付きISO 8601の時刻を使い、同じ点検を記録し直すときも変えない。
記録に失敗しても点検をやり直さず、作業を続け、次の点検でも報告する。

### 自ホストのdotfilesの更新（`dotfiles-update`）

処理中のリポジトリがdotfilesかどうか、このホストが公開を担当するかによらず行い、自ホストだけを更新する。

1. `git rev-parse --abbrev-ref @{upstream}`で追跡ref（例: `origin/develop`）を確かめ、追跡先を`git fetch`する。
   Gitの履歴は取得した追跡refで読み、GitHubの`--branch`と版照会の`--published-branch`にはリモート名を含まない枝名（例: `develop`）を使う。
2. dotfilesの`docs/development/operations-services.md`「公開単位ごとの反映と稼働中のバージョンの確認」に従って公開候補の完全OIDを選ぶ。
   - `develop`: `gh run list -R <owner/repo> --commit <完全OID> --branch develop --event push --workflow CI`で照会する。
     各runの`gh api repos/<owner/repo>/actions/runs/<run ID>/attempts/1`で、該当するpushの初回試行が完了・成功したことを確かめる。
     対象が0件、取得不能、初回が未完了・失敗・取消であれば、そのOIDは選ばない。
     先端が未検収なら、追跡refの祖先のうち同じ根拠を満たす最新のOIDを選ぶ。
     成功したrunの一覧から祖先候補を探した場合も、反映前に同じ条件で初回を確認する。
   - `master`: 既存のリリースの検収を終えた最新のOIDを使う。
     リリースの検収が済んでいない先端や祖先を、CIの成功だけで候補にしない。

   候補で`atk serve versions --published <OID> --published-branch <枝名>`を実行する。
   前回の`update-dotfiles`が終了0で、照会が成功したか、`atk serve`の公開OIDの包含を確認できてHEADとの差だけが残る場合は更新しない。
3. 実行するときは、担当への指示を出し終えた区切りでオーケストレーター自身が`update-dotfiles --published-head <候補>`（Windowsは通常ユーザー権限の`update-dotfiles.cmd`）を実行し、終了コードと手順2の照会の一致を確かめる。
   同時の実行は`update-dotfiles`自身の排他に任せる。
   `atk serve`の稼働版が公開OIDを含む場合でも、起動時のコミットが公開OIDと異なり、作業ツリーのHEADとも異なれば照会は終了1となる。
   HEADとの差だけが残る場合は更新・再起動を繰り返さず、全サービスの検収も未達のままとする。
   他サービスの不一致、稼働版を確認できない場合、反映自体の失敗は手順4で調べる。
   検収済みの候補がない回と、候補との分岐で止まった回は、失敗とせず理由をturnの出力に残して次の期日に確かめ直す（CI失敗は`alerts`が扱う）。
   cleanでないと止まったときは、`mise.lock`だけの差分なら破棄して実行し直し、他は手順4で調べる。
4. 失敗、不一致、時間切れ、普段より明らかに遅い実行は、`update-dotfiles logs`と`sync-report.json`で原因を調べて対処し、自分で直せないものはWIにする。
   直るまでは今のバージョンで巡回を続け、診断と再開の条件をturnの出力に残す。
5. 反映で配布物の世代が変わると（Gitの更新の後の段で失敗したときも）、スーパーバイザーが交代させる。
   後任は読み込んだagent-toolkitと`atk serve versions`のバージョンが反映した公開と一致するかを確かめ、同期結果から再実行かユーザーへの問いかを決める。

### CI失敗とIssue・PR（`alerts`）

対象は、`atk config repos list`の登録のうち`process_loop`が有効で、このホストにローカルの作業ツリーがあるリポジトリとする。
期日ごとに`atk wi check-alerts --configured-repos`を1回実行する。
CIを確かめ、Issue・PRの取り込みを有効にした（`github_issues: true`の）GitHubのリポジトリでは続けてIssue・PRも取り込む。

CI失敗のAWIは原因に合う担当（CI修正）へ、取り込んだIssue・PRはWIの処理へ回す。
同じ実行は最後に、単価表に無いモデルを`atk serve`の推定費用から探し、dotfiles宛てのAWI（`alert_keys`が`model-price:`か`model-price-unnamed`）を起こす。
このAWIは通常のAWIとして選定へ回し、結果の行（`単価表に無いモデルの監視:`）は対象ごとの確認には数えない。
登録と結果を照合し、CIと有効な取り込みの両方を確認できたかを対象ごとにturnの出力に残す。
一部の失敗で全体が非0でも、成功した対象の結果は使う。
中断などで未確認の対象は、登録の不備があれば権限内で解消し、`--configured-repos`の代わりに`--target-repo <作業ツリー>`を指定して確かめる。

### キューの再判定（`queue`）

`agent-toolkit:process-loop/SKILL.md`「選定」に従い、再判定のたびに前回以前の未割当を含む全候補をまとめて取り直し、通常は最古の未割当から割り当てる。
新着の通知と`--new-since`は起床や差分確認に使う。
オーケストレーターの不在中にスーパーバイザーが登録したUWIは、失敗が止むと未回答のままでも終了する。
回答が付いたUWIと期限を過ぎた冷却・延期を確認し、配分は新着に限定せず全候補から決める。

通常の一覧も`atk wi list --configured-repos --jsonl`でまとめて取得し、選定と同じく取得に失敗した対象を確認し直す。
一覧で、根拠も再確認の回数もない冷却期限と、作業で解ける条件（負荷の低下を含む）を待つ冷却期限を、期限前でも外して担当か依存に置き換える。
保留（`hold`）はユーザーのものであり見直さない。

`processing`のまま観測を待つ延期adoptのWI（`## 反映後の観測の再開記録`の最新が「反映後の観測だけが残る」もの）も確かめる。
観測の契機が生じたのに担当が観測していなければ、`agent-toolkit:process-wi/SKILL.md`「反映後の観測と効果記録」のとおり観測担当を付ける。

`atk status`の要対応（`processing_long`・`processing_unknown`・`recheck_repeated`）はオーケストレーターが項目ごとに処置する。
自分の担当の長い処理中は担当の進み具合を確かめて続けるか止めるかを決め、`recheck_repeated`は待ちを続けるか取り下げるかを決める。
同じホストの`unknown`は戻さず選定の対象にもせず、自分のレーンや委譲先の記録で所有者を確かめられたときだけ、その担当として続けるか止めるかを決める。
所有者が`other_host`の処理中は再判定ごとに1回だけ`atk wi reconcile-remote`を実行し（項目ごとに繰り返さない）、すべての所有者のホストに所有を確かめさせる。
所有者が終わっていればそのホストがinboxへ戻すので、実行後に`atk wi list`で読み直し、inboxに戻った項目だけを選定の候補にする。
一部のホストだけ確認に失敗した時（終了コード1）も、成功したホストの結果は有効である。
失敗したホストの項目と、`processing`のままの項目は戻さず、選定の対象にしない。
ユーザーにしか決められない事項（ユーザー自身が着手した`user`の項目を戻すかなど）だけを、`agent-toolkit:confirm-with-user`で確認の要否を決めてUWIで尋ねる。

続けて`atk status`で、取り込み先ごとのレーン数・通常のレーンのWI件数・未割当の件数と指摘を読む。
指摘`lane_underfilled`か`lane_capacity_idle`が出ていれば、待っている関連するWIを既存レーンへ合流させるか、まとめたレーンを起動するかを決める。
件数の基本と合流の条件は`agent-toolkit:process-wi/SKILL.md`「レーン分けと配分」に従う。

続けて`atk wi process-loop status`の件数と、`atk status`の「見込み超過」「未確認」の全件（レーンと止まっている工程）を読み、`agent-toolkit:process-loop/SKILL.md`「処理量の目標と未達時の処置」に従う。

着手する候補がなかったときに限り、CIと同じ対象のうちGitHubのリポジトリで`agent-toolkit:process-wi/SKILL.md`「オーケストレーターの手順」を進める。

### 公開待ちと放置されたレーン（`publication`）

全所有分のレーン（`atk lane delete --list`）と各リポジトリのGitの事実から、統合済みで未公開の変更と、担当が終わったまま片付いていないレーンを確かめる。
公開待ちは`agent-toolkit:process-wi/SKILL.md`「公開の時機と単位（オーケストレーターの判断基準）」に照らして公開担当を起動するか待つかを決める。
放置されたレーンは`agent-toolkit:process-loop-upkeep/references/resource-recovery.md`で片付ける。
