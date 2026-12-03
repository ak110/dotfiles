---
name: release-dotfiles
user-invocable: false
description: >
  dotfilesリポジトリで`develop`から`master`へのリリースPRを作成・マージするとき、
  リリース周期の判定と実施を`agent-toolkit:atk-mode`の作業`process-wi`または公開まで認可された協調モードで行うとき、
  主checkoutをfast-forwardした後に常時稼働する`atk serve`へ反映するとき、
  `rust/claude-statusline/`の変更に伴う`Cargo.toml`のバージョン更新を判定するときに起動する。
---

# dotfilesのリリース運用

必須CIを通った変更だけをユーザーの環境へ公開し、不具合のある配布物や認可外の公開を防ぐ。
公開担当は`develop`の変更が`master`へ出せる条件を確かめ、リリースPRの作成からマージ・反映検収まで進める。
公開範囲はユーザーの明示の指示に従う。
`master`の更新には、必須CIを全て通ったマージコミットを使う。
マージ、再試行、ロールバックは、手順で確認した操作を1回ずつ行い、自動化に委ねない。
リリース周期の経緯は`docs/development/concepts-workflows.md`「developとmasterのリリース運用」、branchの初期化と保護設定は`docs/development/design-release-branches.md`にある。

## developとmasterのリリース運用

対象は`agent-toolkit:atk-mode`の作業`process-wi`と、`operate-ak110-projects`「リリース運用」の恒常的な認可か明示の指定で公開まで担当する協調モードである。
協調モード（自律モードの外の作業）は`agent-toolkit:atk-mode/SKILL.md`、公開担当は`agent-toolkit:process-wi/SKILL.md`「用語」の意味で使う。
統括はprocess-wiかprocess-loopを進めるメインを指す。
通常変更をまとめてPR・CI・同期の固定費を抑えながら、公開済みの変更を`master`で待たせすぎないため、3時間を目安にまとめ、6時間以内にマージする。
統括は統合済みの変更をpushした`develop`のCIが成功した時と、起動コマンドのrelease_checkの項目を受けた時に判定する。
公開を委譲する時は、公開担当にCI成功直後の判定と、必要なPRの作成・マージ・検収を割り当てる。
この範囲に当たらない作業では、手順4で採番してからリリースPRを手で作り、マージの後は`merge-pr`の手順でブランチの同期、CI、必要なリリースを検収する。

1. `develop`へpushする前に、`rust/claude-statusline/`配下の差分（テストとテスト入力だけ、`Cargo.lock`だけの変更を含む）があれば、`rust/claude-statusline/Cargo.toml`の`version`を上げる。
   `release-statusline.yaml`は差分のあるマージごとに`statusline-v<version>`タグを作るため、据え置くと既存のタグと衝突する。
   レーン担当は更新の根拠を計画か引き継ぎ記録へ残し、公開担当はその根拠が統合差分にも当てはまることと、バージョンと`Cargo.lock`の整合を確かめる。
   最終の検証は`.claude/skills/develop-dotfiles/references/verification-publishing.md`「公開前の検証」のとおりpyfltrへ`--enable=statusline-version`を渡し、レーンの途中のcommitでは無効のまま保つ。
2. リリース対象と起点を判定する。
   `git fetch origin develop master`の成功後、`agent-toolkit:commit-changes/references/git-identifier.md`に従って`origin/develop`と`origin/master`の完全OIDを解決する。
   `git log --format='%ct %H' "$master..$develop"`（変数は取得した完全OID）で、`master`に含まれない`develop`の全commitからcommitter日時が最古のものを求める。
   取得に成功して対象が0件なら起点もPRも無い。
   取得失敗は0件と扱わない。
   経過時間と6時間のマージ期限はこの日時から求め、セッションや公開担当が変わってもリセットしない。
3. 次の条件でリリースを開始する。
   WIキューの消化状態は条件にしない。
   - `master`にある不具合の修正を含む`develop`のCIが成功したら、不具合を残さないため時間条件を使わず手順4へ進む。
   - 通常変更は3時間未満ならまとめる。
     3時間に達した後、最初に`develop`へのpushのCIが成功した時点で手順4へ進む。
   - 次の`develop`へのpushが無いか、その公開を待つと期限に間に合わない場合は、新しいpushを待たない。
     3時間経過後の判定でCI成功を確認した`develop`を手順4へ渡す。
     待てるかは、次の公開とCIに加え、PRの作成・必須チェック・マージまでの所要見込みと点検間隔を期限までの残り時間と比べて判断する。
     見込みを立てられない次の公開は待たない。
   - 対象の完全OIDのCI成功を確認できなければ手順4へ進まない。
   - 急ぎの公開では、`agent-toolkit:publish-changes/references/ci.md`「選択の流れ」で製品と無関係だと確かめた補足検査だけを、公開を妨げない別件とする。
     補足検査が必須CIと配布物の生成・来歴から独立し、`origin/develop`先端の完全OIDで必須のpush CIが成功している時だけ手順4へ進む。
     同じ症状が基点にもあるだけでは十分でなく、公開記録に候補OID、比較基点、失敗したrun・job・診断、差分と直近の影響、判断者、別件のWIを残す。
     製品の不具合、帰属不明、必須検査の失敗・時間切れ・証拠不足、別refだけの成功では進まない。
     修正後は通常の統合で`origin/develop`を更新し、更新後の同一OIDで必須検証を取り直す。
     `merge-pr`が確かめる必須チェック・`master`のCIと、対象のランチャー・statusLineの配布物の来歴と検収は省かない。
     CI失敗やforgeの待ちで間に合わない見込みか期限を超えた場合は、期限・阻害・次の確認時機と担当を未達として保存し、未完了の工程から再開する。
   - 公開担当の返却とセッション交代では判定の原本を示し、未確定の次の動作・時機・担当だけを補う。
     終了前に巡回か引き継ぎで次の判定の担当と時機を確保し、確保できなければ未達の見込みとして報告する。
   公開担当は対象の差分・CI・緩和策から、未修正の支障、今出す危険、待つ損失を比べ、結論を同じ記録へ残す（`agent-toolkit:report-to-user/references/report-formats.md`「判断の根拠の引き継ぎ」）。
   統括はその根拠で判断・報告し、時間条件への該当やCI未達だけをユーザーへの影響の説明に代えない。
   リリースを見送る場合は、手順6の反映も行わない。
4. `master`向けリリースPRを作る前にだけ、配布プラグインを採番する。
   通常の`develop`へのpushでは公開用のバージョン番号を据え置く。
   手順2の両OIDの差分から、`.claude/skills/agent-toolkit-edit/references/distribution.md`「判定基準」に従って対象と種別を決める。
   対象のプラグインごとに、`develop`のリリース候補で`uv run --frozen python scripts/agent_toolkit_bump.py --plugin <プラグイン名> <patch|minor|major>`を実行する。
   公開済み`master`に対して必要な種別以上の更新が候補にあれば、スクリプトはバージョンを変えない。
   採番したら`.claude/skills/agent-toolkit-edit/references/distribution.md`「生成物の同期」し、検証してcommitする。
   その候補を`develop`へpushし、CI成功を確認して手順2の両OIDを取り直す。
   PRの`plugin-version`がバージョンの据え置きを検出したら、同じ手順で対象を採番し、候補を更新する。

   同じheadとbaseを持つopenなPRを確かめる。
   照会・作成の直前に手順2の両OIDを確かめ直し、変わっていれば判定し直す。
   PRのheadの完全OIDが判定に使ったCI成功のOIDと一致することをマージへ渡す前に確認する。
   1件なら再利用し、複数なら候補の番号とURLを報告して停止する。
   0件なら、`agent-basics:writing-standards/references/writing-genres.md`「判断と行動を求める記述」の変更説明の基準でタイトルと本文を書き、一時領域へ保存する。
   - 本文はユーザーへの影響と必要な操作を先に短く示し、詳しい証拠は記録（計画、WI、CIのrun）の所在で示す。
   - エンドユーザーに影響する変更を先頭の章に置き、変更の種類ごとに章を分け、変更を1件ずつ項目にして、エンドユーザーが読んで分かる粒度で書く。
   - バージョンは末尾の章にまとめる。
     変更件数で章を省かず、影響・移行手順など読者が探す情報の有無で分ける。
   - 手本は#209である（エンドユーザーに影響する変更、エージェントの作業手順の変更、不具合の修正と試験、バージョンの4章。タイトルは「リポジトリごとの編集制約と推論量の途中変更、一括処理の所要短縮」）。

   作成の直前に`agent-toolkit:review-external-writes/SKILL.md`を読み（タイトルも文面ファイルへ含める）、PRを作る。
5. PRの完全なURLを指定して`merge-pr`を起動し、マージ、ブランチの同期、CIの確認、必要なリリースの検収まで終える。
   `merge-pr`が最初に確認したheadの完全OIDが手順4で確認したOIDと異なれば、マージせず手順2から判定し直す。
   ローカル同期は `merge-pr` が共有依存環境を準備した後に行う。
   先に手動でfast-forwardしない。
   常駐の公開担当は主作業ツリーの同期を統括の直列統合へ引き継ぎ、PR操作とCI検収だけを行う。
   共通CIを再利用した場合も、マージした完全OIDのCI結果を`merge-pr`の手順で確かめる。
6. `master`へのリリースを確認するたびに、`master`を追うホストでは `update-dotfiles` から稼働中のバージョンの確認まで続ける。
   developを追うホストでは、リリースの対象OIDを反映済み（`agent-toolkit:process-loop`の手順4）なら稼働中のバージョンの確認だけを行う。
   未反映（手順4の採番のpush、協調モードや手動のリリースなど）なら、`update-dotfiles`から確認まで行う。
   ホストごとの追跡系統に対応する公開OID・配布物のバージョンを `docs/development/operations-services.md`「公開単位ごとの反映と稼働中のバージョンの確認」の手順へ渡す。
   巡回では統括に、交代によるプラグイン・MCPの反映（`agent-toolkit:process-wi/references/process-wi-all-repos.md`「統括の交代」）を引き継ぎ、その結果と導入済みの両サービスのバージョンの一致が揃うまで公開完了を返さない。
   反映に失敗したら、`agent-toolkit:publish-changes/SKILL.md`「公開工程の続行不能からの再開」に従う。
7. 反映した修正の検収、使い方の案内、ユーザーにしかできない残作業の依頼を分ける。
   採用記録と公開時の検証結果から、検証対象のリビジョンと検証結果、ユーザーにしかできない作業の有無を確かめる。
   - 従来の操作で直る不具合は、公開した配布物の機能を確かめた証拠と手順6で確認した公開・適用の範囲を報告する。
     証拠が足りなければ、公開した配布物を対象にした試験、CI、認可済みで到達できる環境などで先に確かめる。
     証拠がそろっている結果の再試験やユーザーへの再確認は行わない。
   - 実際に使い方が変わる場合だけ、公開時点のガイドと環境別の設定を、`agent-toolkit:process-wi/references/process-wi-publishing.md`「使い方が変わる変更」に従って確かめ、回答不要の案内UWIを登録する。
     表示の再確認や試験の依頼には使わない。
     `develop`へのpushだけの段階では案内UWIを登録せず、後日のリリースでも同じ採用記録から再開する。
   - ユーザーにしかできない作業が必須なら、試験・CI・認可済みの環境で代替できない理由と、残る操作か判断だけを個別に依頼する。
     環境に到達できないことだけを依頼の理由にしない。
     依頼は`agent-toolkit:publish-changes/SKILL.md`「公開工程の続行不能からの再開」と`agent-toolkit:draft-wi/references/uwi-format.md`「ユーザーへ操作を依頼する場合」に従う。
8. PRの作成かマージに失敗した時点で、失敗したリリース工程だけを止め、自動の再試行とロールバックはしない。
   実行とCIの原本から失敗した工程を診断し、次のrelease_checkの項目で手順2から判定し直す。
   ユーザーの権限や操作が要る原因の時だけUWIにする。

返す報告に含める項目: PRのURL、マージコミットの完全OID、CIとReleaseのrunの結果、環境別の公開OIDと両サービスの確認結果、再開後の確認結果、検証した配布物のバージョンまたはコミットと検証結果。
登録した案内UWIと、ユーザーにしかできない残作業も含める。
停止した場合は、外部の状態と再開に必要な情報を示す。
