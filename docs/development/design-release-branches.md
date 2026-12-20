# developとmasterのbranch・リリース設計の設計記録

[設計記録の索引](design.md)

## developとmasterのbranch・リリース設計

`develop`を開発用branch、`master`をリリース用branchおよびGitHubのdefault branchとする。
`master`への更新はPRのマージコミットだけに限定し、直接pushを許可しない。
PRの作成は、条件が成立する`agent-toolkit:atk-mode`の作業`process-wi`と、恒常的な認可または明示指定により公開まで扱う協調モードではエージェントが実施する。
公開範囲の明示指定を優先し、それ以外では手動で行う。
リリースの手順は[release-dotfiles「手順」](../../.claude/skills/release-dotfiles/SKILL.md#手順)が定める。
head branchの機械的な限定は設けない。

## release branch

リリースは、push CIが成功した`develop`のcommitを起点に`release/<YYYY-MM-DD>-<HH>`（緊急便は`release/<YYYY-MM-DD>-urgent-<HHMM>`）を作って行う。
採番のcommitはrelease branchだけに積み、PRは`release/<名前>`から`master`へ出す。
`develop`の統合はリリース中も止めない。
マージ後は`atk lane merge-release`が統合先の排他の中で`master`を`develop`へmergeし、同じ担当が取り込みの完全OIDを検証して同じ工程で `origin/develop` に届ける。
`develop`へ書き込むのは統合先を持つ担当だけに保ち、GitHub Actionsなど別の書き手から`develop`へpushしない。
別の書き手がpushすると、手元の統合先と`origin/develop`が分岐し、次の公開のたびに取り込みのレーンが要るためである。
取り込みが遅れても、次の便の`scripts/release_dotfiles.py prepare`が候補へ公開済み`master`を取り込んでから採番するため、PRは競合しない。
公開担当はリポジトリごとに1か所を登録し、候補の選定と作成には統合と同じ判定を使う。
担当が替わっても、前の担当は統合済みの候補の公開と、作成済みの便のマージと同期を終える。
便が重ならないよう、originに名前を問わず`release/*`があれば次の候補を選ばず、新しいbranchも作らない。
release branchはマージ後に削除する。
マージ前に候補を作り直す場合の削除条件は[release-dotfiles「手順」](../../.claude/skills/release-dotfiles/SKILL.md#手順)の工程8に従う。
atk-launcherとstatusLineの配布物のReleaseは、release branchのCIの成功を受けてマージより前に公開する。
`master`を追跡するホストはマージ直後から取り込んだソースに対応するReleaseを名指しで取得し、なければ`update-dotfiles`の失敗にするため、`master`へ入る時点で公開済みでなければならない（2026年12月9日）。
`master`のCIの成功後に公開していたときは、マージから公開までの数分から十数分の間に取り込んだホストに古いバイナリが残った。

撤去したもの: 候補を`develop`の先端で固定して採番を`develop`に積む方式（`atk lane integrate-publication`と、統合先が進むと候補を捨てる分岐）、マージ後に`origin/develop`を`origin/master`へ直接pushする同期、公開前の手元の広域検証。
固定方式では公開が終わるまでレーンの統合が待ち、広域検証は一律600秒の上限で打ち切られてやり直しになった（2026年12月4日）。
広域検証はCIの全体実行と重複するため、候補のOIDで成功したpush CIとrelease branchのCIを根拠にする。

## 便と締切

便は毎日8:00・12:00・17:00・22:00・3:00（ホストのローカル時刻）で、締切は各便の1時間前とする。
締切までにpush CIが成功した`develop`の最新のcommitを候補にする。
締切を1時間前に置くのは、便の時刻までに`master`へ届けるためである。
2026年12月4日の観測で、`develop`のpush CIは約10〜17分、マージ後の`master`のCI（再利用）は約2分かかった。
release branchのCI、PRの作成とマージ、反映の検収に担当の操作を加えて30〜45分と見込み、1時間で余裕を持たせた。
締切の時点で成功しているCIだけを候補にするのは、実行中のCIを待つと公開の時刻が読めなくなるためである。
締切の直前に統合した変更は次の便へ回る（便の間隔は4〜15時間）。
進行に支障が出る不具合の修正はこの待ちを許さないため、緊急の修正が`master`へ未反映のときは、`atk wi process-loop`のオーケストレーターが便を待たず緊急便を始める。
緊急便の候補はそのWIの修正を含むcommitに限る（`candidate --require-wi`）。
便の締切は`agent_toolkit/_atk/wi/process_loop_release.py`が算出し、スーパーバイザーは締切を過ぎたときにオーケストレーターを起こす。

repository設定ではマージコミットを有効にし、squash merge、rebase mergeおよびauto-mergeを無効にする。
マージ後のbranch自動削除も無効にし、エージェントが同期状態を検収した後にだけ次の工程へ進める。
GitHubのdefault branchは`master`のまま維持する。

`master-release-pr`という固定名のactiveなbranch rulesetを1件だけ使用する。
rulesetのbypass主体は空にし、PR経由の更新、会話threadの解決、最新の`master`を含む次の10必須check、削除禁止およびforce push禁止を設定する。

- `test-linux`
- `test-windows`
- `python-lint (3.15)`
- `pytest (3.15)`
- `pytest-toolkit (3.15)`
- `rust-lint`
- `statusline-version`
- `browser-e2e`
- `update-dotfiles-upgrade (windows)`
- `Dependency Review`

リリースPRのCIが共通の検証を省いても、検証されていない内容は`master`へ入らない。
PRの`pull_request` runは非所有の別名（`test-linux (non-owner)`など）しか作らないため、9件の共通の必須checkはPRのheadのcommitに付いたrelease branchの`push` runの結果だけで満たされる。
そのrunが未完了・失敗・取消なら必須checkが未成功のままでマージできず、headを更新すると新しいcommitの`push` runが必要になる。
最新の`master`を含むことを求める設定により、マージ結果のtreeはheadのtreeと同じで、検証したtreeがそのまま入る。
`Dependency Review`は`master`向けの`pull_request`ごとに経路の限定なしで実行される。
2026年12月5日にPR #309のhead（ccc0e6687）のcheckを照会し、必須名のcheckが`push` runのsuiteだけに付き、`pull_request` runのsuiteには`(non-owner)`名と`Dependency Review`が付くことを確かめた。
rulesetの必須checkやこの名前の分け方を変えるときは、release PRの非所有判定（`scripts/ci_owner.py`）の前提が崩れないかを同時に確かめる。

## 定時便の開始と記録

`atk config repos list`で巡回先と公開担当を調べる。
巡回先の作業ツリーに`.claude/skills/release-dotfiles/scheduled.md`があり、公開担当がこの場所と一致した場合だけ、スーパーバイザーが締切を過ぎた便を自動で開始する。
別の場所が公開担当ならそこでの処理を確認し、こちらでは起動しない。
公開担当が未設定のときは自動起動を待たず、公開の前提を確認する。
協調モードなど自動起動しない便は`.claude/skills/release-dotfiles/SKILL.md`の手順で始める。
起動の鍵は締切と試行番号から作る。
担当が作業中なら待ち、交代後も同じ便の処理を続ける。
候補の選定と退行の判断は公開担当が行う。
締切の伝言だけでは処理済みにしない。

公開担当の場所で`atk wi process-loop status --local`の「記録:」にあるディレクトリを開く。
スーパーバイザーはその直下の `scheduled-releases.json` に未処理の便と直近の結果を保存する。
対象の締切（cutoff）と状態（status）を確認し、未処理なら前回の試行（previous）で中断理由と再開位置を調べる。
公開担当は試行別のディレクトリに候補選定の出力と結果を残す。
候補なし、または未修正の退行だけを見送りとする。
画面の概要は同じ記録を読み、監査役は起動時の写しを読む。

起動が未確定のまま10分経つと試行を交代する。
起動に失敗した試行は、担当が始まっていないので記録先と起動の依頼を残さず、失敗の理由だけを便の状態に残す。
再試行の間隔は2分から倍に延ばし（上限30分）、6回失敗したら止める。
利用枠切れは回数に数えず、解除の時刻に起動し直す。
止めた便は未処理のまま画面と監査に出し、次の便の締切が来たら、より新しい候補を扱う次の便に任せて見送りとする。
担当が一度も始まらなかった便も同じく見送る。
起動の結果が未確定の便と、担当が途中で止まった便は、次の締切の後も続ける。
起動の前に、`master`の履歴に`release/<日付>-<時>`のマージがあるかを確かめ、別の担当が公開した便は起動せずに終える。
自分の担当が途中で止まった便は、公開後の検収が残りうるため、この判定で終えずに続きを起動する。
2026年12月21日の導入直後、担当名に使えない文字があって起動が毎回失敗し、公開済みの2便を約2分おきに試し続けて空の記録先が32個残った。
試験は、組み立てた担当名を起動入力の検査に通して確かめる。
工程1の記録はscheduled-releases.jsonで担当が確定した試行だけが作れる。
手前の候補の公開は退行の根拠と同じ便に残す。
中断時の記録と再開方法は`.claude/skills/release-dotfiles/scheduled.md`に置く。
