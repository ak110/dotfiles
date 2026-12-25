# 公開前の検証とCI

守る結果: CIが無効化しているローカル専用のチェックをpush前に確実に通し、CIの初回の結果を確かめて、不具合のある配布物がホストへ届く事態を防ぐ。

## 公開前の検証

push前に手元で回す検証は、`agent-toolkit:publish-changes/SKILL.md`「検証とCI」手順3で比較する。
`develop`へは次節の`公開前チェック`を済ませてからpushし、CI全体を並行させる。
レーンか取り込みで対象と同じtreeに対して済んだ`全体検証`は繰り返さない（次節の3つのチェックを除く）。
リリースの候補はpush CIが成功した`develop`のcommitから選ぶため、`develop`のCIの失敗はリリースを止めない。

- 既存の公開用checkoutでは、反映後の最初のpushより前に`make install-plugin-version-hook`でバージョンのチェックを導入する。

## 公開前チェックとCIだけが実行するチェック

次の3つを実行し、成功の行を確かめてから公開する（省ける条件は`.claude/skills/develop-dotfiles/SKILL.md`「検証で守ること」）。
公開担当の返却の「実行した公開工程」には、それぞれの結果か、再利用した成功記録の所在を書く。

1. `make sync`で仮想環境を`uv.lock`と`.python-version`へ合わせる。
2. `uv run --frozen pyfltr run --commands=function-hooks-types`を実行する。
   成功とするのは、終了0で、チェックの出力に「型のバージョン確認: 使用した全ての型がPATH上のClaude Codeと一致 <版>」の行がある時だけである。
   成功時は出力が省かれるので、`header`レコードの`run_id`を渡した`uv run --frozen pyfltr show-run <run_id> --commands=function-hooks-types --output`で読む。
   止まった時とこの行がない時は、チェックの出力が示す操作で同じ版の型を用意し、再実行する。
   型は同版の`plugin-authoring`を起動した会話が作るので、既存の会話がなければ、認可と利用枠の内で新しく起動する。
   できなければ暫定の結果と理由を返す。
   成功記録を再利用する時は、その行の版が今の`claude --version`と同じことも確かめる。
3. `uv run --frozen pyfltr run --no-fix --no-always-targets --commands=claude-plugin-validate --short-static=claude-plugin-validate <ファイル...>`を実行する。
   ファイルには`git ls-files '*.claude-plugin/plugin.json' '*.claude-plugin/marketplace.json'`が出す全件を渡す。

`plugin-version`は、リリースのCIと`scripts/release_dotfiles.py prepare`が確かめるので、手元では実行しない。

### Windowsだけで動く変更

Windowsの分岐の実装、公開ランチャー、テストの入力・配置・共有fixtureを変え、同じ結果を手元で観測できない時は、公開branchへ反映する前に認可済みの候補branchの既存CIでWindows側を確かめ、合否もそこで確定する。
Linuxで模した判定値と実Windowsの保証の分け方は`agent-basics:testing-standards/SKILL.md`「プラットフォーム分岐の検証」に従う。

pushできない実装担当は、レビューの前にWindows実機を使うかを決める（`pytest.mark.windows`の試験かWindows固有の分岐を変え、接続を認可されたホストがある時は実機を勧める）。
使う時は、検証するcommitを`git bundle`で渡し、Windows上の一時領域の複製のHEADが検証するcommitと一致することを確かめ、`uv sync --frozen`の後に変更した試験だけを実行し、自分の複製とbundleを片付ける。
使わない時はWindows未検証を検証結果に明記する。

Windows実機のテストにはテスト側へ`windows` markerを付ける。
CIの領域選択を変えるときは、選ばずに成功とした結果と判定の失敗・出力の欠落を分け、必須check名と失敗の伝播を保つ（Pythonのpytest・lint、完全導入と更新の検証には領域の選択を当てない）。

## CI試験の初回結果を確認する

`develop`へpushしたCIの待機は、push前に保存したbaselineを使い、`atk run-script wait-ci -- --baseline <baselineの絶対パス> --sha <実際にpushした完全SHA> --timeout 1200`とする。
12分かかった実績（run 49299098729）と順番待ちの余裕を見込んだ待機の上限で、CIの所要の改善判断値とは別の値である。
呼び出し元の実行上限が短い時はバックグラウンドで待機を起動し、終了の通知を待つ。

所要の記録と改善判断には `.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」を使う。
CIへの対策の効果を確かめる時は、対策を含む最初のOIDと反映日時を起点に、その後のpush（`develop`の新しい20件）とPR（直近30日の全件。3件未満は件数不足）を分けて数える。
各runは集約jobでなく、初回（`attempts/1`）のjobとstepで見て、直下とtoolkitの両方のpytest stepが実行されたrunだけを対象にする。
失敗の原因（製品、無関係な試験、原因不明）、時間切れ、取消、試験未実行、証拠の欠落を分け、不足や原因不明があれば無関係な失敗0件を確認済みとしない（公開は止めない）。

## 公開した変更でCIが失敗したとき

変更と無関係な試験の失敗は、`agent-basics:bugfix/references/prevention-and-ci.md`「試験の成否が揺れた時の扱い」に従う。
同じcommitの再実行で通れば、AWIへ記録して、取り込みと`develop`への公開を先へ進める。
`master`への公開は、原因の調査が終わっていないことだけでは止めず、`.claude/skills/release-dotfiles/SKILL.md`工程1の既知の退行の確認に当たる時だけ止める。

次のどれかが起きたら、直し方を考える前に、原因の変更を取り消す。

- `develop`のCIが、同じcommitの再実行でも落ちた。
- 反映したホストで、更新・担当の起動・WIの同期・検証・公開のどれかが止まった。

見つけた担当（CIの失敗では、`CI修正待ち`を返す公開担当）は、オーケストレーターへ対象OIDと証拠を知らせる。
オーケストレーターは、工程`execute`の担当を1つ起動して復旧を任せる（以下「復旧の担当」。会話が公開した時は、その会話が兼ねる）。
復旧の担当は、次のとおり進める。

1. 原因の変更を、直前に成功したcommitとの差か、外すと直ることで確かめる。
   外部の障害と、原因の変更が分からない時は取り消さない。
2. 工程`chores_fast`の担当に、本書「取り消しの手順」を渡して起動する。
   競合や手順にない事態で止まったら、自分で引き取る。
   「実行レビューが要る」と返ったら、`atk wi start-processing <取り消しのWI>`で自分の担当にしてから、`exec-review`にWIとブランチを渡す。
   合格したら`atk wi return-to-inbox <取り消しのWI>`で戻し、手順5から自分で続ける。
   不合格なら、取り消しのWIを`atk wi reject`で終え、追加修正へ進む。
3. 結果を`atk wi show <取り消しのWI>`で5分ごとに見る（マージキュー担当からの知らせは、復旧の担当には届かない）。
   - 採用済み: 取り消しが`develop`に入った。
     対象のWIの全部に`## 取り消した変更（<取り消しのWI>）`があることを確かめ、なければ`.claude/skills/develop-dotfiles/references/merge-queue.md`「取り消しが入った時」を自分で行う。
     それから復旧を報告する。
   - `## 列から戻した変更`がある: 本書「取り消しが入らなかった時」に従う。

同じWIの変更から2個目の不具合が見つかった時は、工程`execute`の担当が、取り消すか直すかを影響で決める。

追加修正で直すのは、「取り消しの手順」で戻せなかった時と、コードだけを戻すと別の害が出る変更（保存済みのデータの形式を変えた後など）の時に限る。
追加修正は、レビューを受けて`atk lane submit`で渡す。

Git上の取り消しだけで稼働環境は戻らない。
反映済みの障害では稼働環境の復旧の要否と認可を別に確かめる。
公開中の便に含まれるWIは、`develop`で取り消し、次の便か緊急便で届ける。

### 取り消しの手順

起動の本文で、取り消すWI、原因を確かめた証拠、リポジトリ（以下`REPO`）、記録先のディレクトリを受け取る。
`<WI>`には`.md`まで含めたファイル名を書く。
中身は手で直さない。
止まる時は、作業ツリーを消してから、起きたことと実行したコマンドを報告する。
手順3で作ったWIがあれば、`atk wi reject <取り消しのWI> --note '<止まった理由>'`で終える。

#### 1. 準備

記録先の下に作業ツリーを作り、以後のコマンドはその中で実行する。

```sh
git -C <REPO> fetch origin
git -C <REPO> worktree add --detach <記録先>/tree origin/develop
```

取り消すcommitを、新しい順に並べる。

```sh
git log --no-merges --grep='^WI: <WI>$' --format='%H%n%B' origin/develop | grep -E '^[0-9a-f]{40}$|^WI: '
```

1件も出なければ、WIのファイル名を確かめ直し、それでも出なければ止まる。
ここに`WI:`の行が出たWIの全部を「対象のWI」とする。
commitを共有する別のWIも含むが、そのWIだけのcommitは取り消さない。

`atk wi show <WI>`の`処理日時`で、変更が入った時刻を確かめる（採用前で`処理日時`がなければ、入った直後とみなす）。
24時間を過ぎていれば「レビューが要る取り消し」とし、手順4まで同じように進める。

#### 2. 取り消す

全部のcommitを新しい順に渡し、終了コードを見る。

```sh
git revert --no-commit <commit> <commit> ...; echo "終了$?"
```

- `終了0`: 取り消せた。
  手順3へ進む。
- ほか: `git revert --abort`で元へ戻し、「ブランチごと取り消す」へ進む。

##### ブランチごと取り消す（競合した時だけ）

同じブランチで入ったWIを、WIの本文の`先端:`の一致で探す。

```sh
L=$(atk wi show <WI> | grep -E '^先端: [0-9a-f]{40}$' | tail -1); echo "$L"
atk wi grep --state=all --target-repo=<REPO> -l -F "$L"
```

`先端:`の行が出ないか、出たWIが`<WI>`だけなら止まる。

出たWIの全部で、手順1のコマンドの`--grep='^WI: <WI>$'`をWIごとに並べてcommitを取り直し、上と同じ`git revert --no-commit`へ全部を渡す。

- `終了0`: `WI:`の行が出たWIの全部を「対象のWI」にして、手順3へ進む。
- ほか: `git revert --abort`で元へ戻して止まる。

mergeのcommitは取り消さない。
`develop`をブランチへ取り込んだmergeと見分けられず、無関係な変更まで消えるためである。

#### 3. 取り消しのWIを作る

本文に次を書く。
frontmatterには`kind: bug`と`priority: high`を書く。

- H1の「<元の表題>を取り消す」（元の表題は、`atk wi show <WI>`の本文のH1）
- `## 反映内容と反映先`
- `## 調査結果と判断根拠`（次の2行を必ず書く）
  - `- 原因の証拠: <証拠とrunのURL>`
  - `- 対象のWI: <全部のファイル名>`
- `## 完成条件`

```sh
atk wi add --source revert --target-repo <REPO> --body-file <本文>
```

#### 4. commitしてブランチを送る

`<取り消しのWI>`は手順3の出力のファイル名、`<番号>`はその末尾の3桁とする。

```sh
git commit -m 'revert: <元の表題>を取り消す' -m '<原因を1文で>' -m 'WI: <取り消しのWI>'
uv sync --frozen
uv run --frozen python scripts/pyfltr_precommit.py --review-static origin/develop
git push origin HEAD:refs/heads/handoff/revert-<番号>
git rev-parse HEAD > <記録先>/revert-commit
```

commitかpushの前のチェックが失敗したら止まる。

「レビューが要る取り消し」なら、WIとブランチを残し、作業ツリーを消して、「実行レビューが要る」と、取り消しのWI・ブランチ・手順2で取り消したcommitを返して終える。

#### 5. マージキューへ渡す

次のとおり原稿を作り、取り消しのWIへ追記する。
`取り消すcommit:`には手順2で取り消した元のcommitを、1件を1行で書く。
取り消しのcommitの値は手で書かず、手順4で保存したファイルから入れる。
レビューを受けた時は、`実行レビュー:`に、省いた理由の代わりに返却の絶対パスを書く。

```sh
cat > <記録先>/handoff.md <<EOF
---
merge_branch: handoff/revert-<番号>
---

## 実装と検証の結果

先端: $(cat <記録先>/revert-commit)
取り消すcommit: <元のcommitの完全OID>
実行レビュー: 省いた（24時間以内の変更で、手編集なしで戻り、原因の証拠がある）
EOF
atk wi edit <取り消しのWI> --append --body-file <記録先>/handoff.md
```

マージキューは取り消しを先頭に置き、CI全体を通してから、ほかの変更より先に取り込む。
対象のWIは、取り消しが入った後に、マージキュー担当が開き直す。

#### 6. 終える

`git -C <REPO> worktree remove --force <記録先>/tree`で作業ツリーを消す。
取り消しのWI、取り消したcommit、対象のWIを報告する。

### 取り消しが入らなかった時

マージキュー担当は、入らなかった取り消しのWIを`inbox`へ戻し、理由を書いて知らせる。
対象のWIは元のままなので、復旧の担当は取り消しのWIだけを`atk wi reject <取り消しのWI> --note '<理由>'`で終え、次のとおり続ける。

- CIが落ちた: 原因の判定が誤っている。
  `develop`には元の変更が残る。
  原因を調べるAWIを`priority: high`で作り、調べ直す。
- `develop`と競合した: 「取り消しの手順」を手順1からやり直す。
  また競合したら、追加修正へ進む。
- マージキューが`unfit`とした: 示された理由を直し、手順1からやり直す。

## 公開前フックの仕様

`make setup` はGit pre-pushフック（`scripts/check_plugin_version.py --pre-push`）を導入する。
既存の別のpre-pushフックは上書きしない。
フックは作業ツリーではなくGitが渡す各行の新旧OIDを使い、送信先ごとに次を確かめる。

- `refs/heads/master`（非削除行）: 配布物に差分があるプラグインのバージョンが上がっていることを確かめ、比較基点が無いときは失敗にする。
- `develop`・`master`・`main`・`release/*`・`ci-candidate/*`・`handoff/*`以外のブランチ（一時ブランチ。再pushを含む）: 送るcommitに対する`--review-static`の成功記録が無いときは送信を止め、実行コマンドを示す。
  有効な記録は、HEADが一致し、基点がそのHEADの祖先で統合先に含まれるものとする。
- `develop`・`master`・`main`・`release/*`・`ci-candidate/*`・`handoff/*`、ブランチの削除、統合先（`develop`か`origin/develop`）に含まれるcommit、ブランチ以外のrefは`--review-static`の成功記録を求める対象から外す。
  `ci-candidate/*`は、`scripts/ci_candidate.py`がpushの前に同じ条件の成功記録があるかを確かめ、なければチェックを動かす（マージキューの検証`scripts/merge_queue_verify.py`から呼ぶ時は省く）。
  `handoff/*`は、`atk lane submit`がpushの前に`scripts/merge_queue_verify.py`で先端を確かめる。
  取り消しの手順が直接pushする`handoff/revert-*`は確かめる仕組みがないため、手順どおり先に`--review-static`を通す。

## CIで持つ検証

共通の検証は`.github/workflows/common-checks.yaml`にあり、`ci.yaml`の`common-ci-owner`が、runごとに次のどれかに決める。

| run | 動く検証 |
| --- | --- |
| 作業ブランチ・`ci-candidate/*`・release branchへのpush、作業ブランチから`master`へのPR | 共通の検証 |
| 候補のCIに成功したcommitの`develop`へのpush | 比較元が同じなら共通の検証は動かない。違えば`compare-base-lint`だけが動く |
| release branchをマージした`master`へのpush | 共通の検証は動かない |
| 上の再利用の条件を満たさない`develop`・`master`へのpush | 共通の検証 |
| リリースPRの`pull_request` | 共通の検証は動かない（release branchへのpushのrunが持つ） |

`handoff/*`へのpushではCIが動かない。
共通の検証が動かないrunでは、`common-ci-owner`のログが示すrunの結果を、検証済みの根拠として読む。

下の名前のうち、`plugin-version`以外は、CIでは前に`common-checks /`が付く。
`master`の必須checkは`common-checks / required / result`、`plugin-version`、`Dependency Review`である。
`common-checks / required / result`は、共通の検証の結果をまとめ、release branchへのpushと`master`向けPRだけで動く。
ほかのrunの合否は、run全体の結論と各jobの結果で読む。

静的チェックは`python-lint / python-lint-other (3.15)`が担い、tyを含むlint（`pyfltr ci`）と性能回帰の比較を動かす。
`compare-base-lint`で動く時の名前は`compare-base-lint / python-lint-other (3.15)`になる。
外すチェックは`.github/workflows/python-lint.yaml`の`--disable`にある。
PowerShellの静的チェックは、`pwsh`を持つ`test-linux`が`scripts/ci_powershell_lint.sh`で行う（`python-lint-other`の`powershell-analyzer`は、`pwsh`が無いため省略されて成功する）。
Python 3.15のpytestは、直下を2分割した`pytest (3.15, 1/2)`・`(3.15, 2/2)`と、toolkitを5分割した`pytest-toolkit (3.15, 1/5)`〜`(3.15, 5/5)`が担う（分割は`--test-shard`）。
どれもコンテナーのGitで各テストを1回実行する。
共通の検証が動くrunは、どのブランチでも同じコマンドで全件を実行する。
これらと次のジョブはローカルの`make test`の外にある。

- `test-windows`で始まるjobは3種類ある。
  `test-windows (tests, 1/2)`と`(tests, 2/2)`は`windows` markerの試験を分けて実行する。
  `test-windows (codex, atk-launcher)`はCodex統合・公開ランチャー・`rust/atk-launcher/`の検証、`test-windows (install)`は`install.ps1`の初回導入とバックアップを確かめる。
- `update-dotfiles-upgrade (windows)`: 以前のバージョンからのupdate-dotfilesによる更新。
- `test-linux`: 旧版を適用して候補へ更新する工程、新規導入・主要ファイルを確認する工程、PowerShellスクリプトの静的チェック、コンテナーで動かせない試験（`linux_vm` marker）を、1つのjobで順に実行する。
  先の工程が失敗しても後の工程は実行するため、失敗した工程は、ログの`工程結果:`の行の工程名（`upgrade`、`install`、`verify-install`、`powershell-lint`、`vm-tests`）と終了コードで見分ける。
  失敗したjobのログと、そのattemptの `diagnostic-logs-<job>-<attempt>` を確認する（`<job>` はworkflow定義上の識別子）。
- `skip-check`: どのjobでも`skip`だった試験の名前を示して失敗する（`scripts/ci_skipped_tests.py`）。
- `rust-lint`: `rust/claude-statusline/`と`rust/atk-launcher/`（Linux）のcargoによる検証。
- `plugin-version`: release branchと`master`へのpush、`master`向けPRで、配布物が変わったプラグインのバージョンが上がっていること。
- `browser-e2e (1/3)`〜`(3/3)`: 実ブラウザーE2E（ローカルでは`make test-browser`）。

通常branchのpushは`develop`、PRはbaseとの共通祖先からの変更領域で、`common-ci-owner`が`rust-lint`（Rustとfixture）と`browser-e2e`（Pythonとserve）を選び、文書だけの変更では両方を省く。
共有設定、未知の変更、比較不能、初回push、`master`・`develop`・release branch・`ci-candidate/*`へのpushは両方を実行する。
