# 追従一覧：CIとテスト

## Linux CIの共通方式をコンテナーにそろえる

- 項目ID: linux-ci-use-common-container
- 実施日: 2026年11月
- 内容: 通常のLinux CIにpyfltr公式イメージを使う
- 理由: 公開待機と検証対象の集合を保ったまま、現在成功する共通方式を維持する
- 当てはまる条件: 通常のLinux CIに属する静的解析、テスト、ブラウザーE2E、配布物を検証するジョブ。
  例えばpyfltrの `distribution` は配布物の検証なので含め、成果物を公開する配布・リリースは除く
- 過去の比較: ホストの方が短いジョブもあるが、ホストではpytest直下が導入とキャッシュの保全で失敗した。
  一部の短縮より、既存のCIジョブを成功させることを優先するため、ホストへ移す案は採らない
- 適用方法: dotfiles、pyfltr、pytilpack、glatasksの通常Linux CIはコンテナー実行を維持し、smprもこの方式へそろえる。
  smprは `8b77d91` で適用し、CI run `45117053953` でLinuxとWindowsが成功した。
  dotfilesのホスト上のセットアップとRustの検証は維持する。
  実行不能な重複管理を防ぐためgvにLinux CIは新設せずWindows CIに任せ、lcのLinuxセットアップ・glatasksのDocker Compose・pyfltrの環境互換性テストは維持する
- 参照先: [dotfilesの比較run](https://github.com/ak110/dotfiles/actions/runs/45116121628) と[開発環境とCIの変更](../../operate-ak110-projects/SKILL.md#開発環境とciの変更)
- 適用済みの見分け方: 対象ジョブがコンテナーを使い、各プロジェクトの既存CIが成功している

## CIキャッシュを依存入力に対応させる

- 項目ID: ci-cache-by-dependency-inputs
- 実施日: 2026年11月
- 内容: 必要なサブディレクトリだけを保存し、依存入力が同じ実行では保存を省く
- 理由: イメージ同梱分の再圧縮と、不要になったバージョンの累積を減らす
- 当てはまる条件: GitHub Actionsで実行ごとに変わるキーや前方一致の復元を使い、キャッシュを毎回保存している
- 適用方法: 推奨ガイドのCI節に沿って増分と再取得時間を測り、対象・入力ハッシュ・イメージ識別・保存するジョブを決め、同じ入力の2回目で保存がないことを確認する
- 参照先: `github.com/ak110/pyfltr`の`docs/guide/recommended.md`「CI」と`.github/workflows/ci.yaml`
- 適用済みの見分け方: キーが依存入力を反映し、対象が必要な領域に限られ、完全一致の復元後は保存を省くことがActionsログから分かる

## 検証範囲を保ってCIを短縮する

- 項目ID: ci-runtime-and-job-structure
- 実施日: 2026年10月〜12月
- 内容: ジョブの責務分離、重い検証の独立実行、変更領域の選択と、順番待ちを含む所要基準を整える
- 理由: 同じ準備や検証の重複と資源競合を減らし、CIの待ち時間を抑える
- 当てはまる条件: 直列実行、重い検証の同居、無関係な領域の検証、所要基準の欠如、順番待ちを除いた所要基準、必須checkに要らない場面でも動く結果の集約ジョブのいずれかがCIにある
- 適用方法: CIの作成から順番待ちを含めて所要を測り、順番待ちと、律速ジョブの準備・本体・後処理に分けて見る。
  検証する項目の集合を保って分割し、同時に動くジョブ数に上限があれば、順番待ちを含む全体で前後を比べる。
  結果の集約ジョブは、必須checkに要る場面だけで動かす。
  変更領域を選ぶCIでは、未知の変更を全体の実行へ戻し、失敗を必須checkへ伝える。
  所要基準は、プロジェクトの実績から定める
- 参照先: 次のとおり（どれも`github.com/ak110/dotfiles`）。
  - `.github/workflows/ci.yaml`: 動かすジョブの選択と結果の再利用
  - `.github/workflows/common-checks.yaml`: 分割と、必須checkに要る場面だけのまとめ
  - `.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」
- 適用済みの見分け方: 必須チェックの集合と失敗伝播が検証され、変更領域の選択理由と、順番待ちを含む全体・律速ジョブの所要時間を基準と比較できる

## 試験の途中終了でも失敗名を保存する

- 項目ID: preserve-test-failures-before-interruption
- 実施日: 2026年10月
- 内容: テストごとの名前と結果を逐次出力し、中断前に実行が終わり失敗したテストを保存ログから識別できるようにする
- 理由: 最後の詳細表示へ到達しない場合にも、調査と再検証の対象を選べるようにする
- 当てはまる条件: CIで失敗したテスト名を実行末尾の出力だけから得る
- 適用方法: 詳細進捗の出力を既存の収集へ加え、巨大な自動IDは短い明示IDへ直し、途中終了のログでも失敗名・外側終了状態・未完了範囲を区別する
- 参照先: `github.com/ak110/dotfiles`の`.github/workflows/common-checks.yaml`と`.github/actions/prepare-python-check/action.yml`
- 適用済みの見分け方: pytestなら詳細表示の引数があり、打ち切った保存ログにも完了済みの失敗node IDと結果が残る

## 任意pytestをマーカーで選択する

- 項目ID: pytest-explicit-optional-marker-selection
- 実施日: 2026年10月
- 内容: 任意実行のテスト群を環境変数の全件skipからマーカーの選択へ移す
- 理由: 実行条件の指定忘れで1件も実行しなかった検証を、成功と取り違えないようにする
- 当てはまる条件: 環境変数がないとテスト群全体がskipされ、pytestが終了0になる
- 適用方法: テストへ専用マーカーを付け、通常設定で除外し、明示実行のタスクから選択し、選択0件の非0終了と明示実行の成功を確認する
- 参照先: `github.com/ak110/dotfiles`の`pyproject.toml`、`Makefile`
- 適用済みの見分け方: 任意指定の欠落を全件skipで扱わず、通常実行では除外し、該当ファイルだけを無指定で起動した場合は収集0件の非0になる

## LinuxからWindows向けにビルドする

- 項目ID: linux-windows-cross-build-setup
- 実施日: 2026年10月
- 内容: Linuxの環境構築を1タスクにまとめ、Windows向けのビルドと可能な検証を実行する
- 理由: Windows専用アプリでもLinuxで開発し、コンパイルや静的解析の不良を早く検出する
- 当てはまる条件: Windows向けの.NETまたはRust製品をLinuxから開発する
- 適用方法: .NETはWindows targetingの有効化、Rustはcargo-xwinなどを比較し、setup・test・buildへ接続し、Linuxで実行できないテストや除外機能を明示してWindows CIで検証する
- 参照先: `github.com/ak110/lc`の`Directory.Build.props`と`mise.toml`、`github.com/ak110/gv`の`mise.toml`と`scripts/setup_linux.py`
- 適用済みの見分け方: `setup-linux`後に通常のtest・buildタスクが成功し、Windows用exeを生成でき、Linuxで未実行のテストはWindows CIが担う

## Windowsの試験反復をCIへ分ける

- 項目ID: windows-ui-test-repetition-in-ci
- 実施日: 2026年10月
- 内容: 対話デスクトップの資源を使うテストの性質と、ローカル検証・CI反復の使い分けを記す
- 理由: ウィンドウの開閉などによって、対話中のユーザーの作業を妨げることを防ぐ
- 当てはまる条件: 通常テストが実ウィンドウ、WinForms、Direct2DなどのOS・UI資源を生成する
- 適用方法: `AGENTS.md`へ対象テストと影響を記し、ローカルは通常検証に必要な回数とし、反復測定や反復再現を一時ブランチのWindows CIへ割り当てる
- 参照先: `github.com/ak110/gv`と`github.com/ak110/lc`の`AGENTS.md`にある注意点の章
- 適用済みの見分け方: テストの実行前に読む手順から、非表示の実UI資源も含めた反復先と、通常の単発検証を継続できることが分かる

## テストの配置と準備処理を整理する

- 項目ID: test-layout-and-shared-setup
- 実施日: 2026年10月
- 内容: 実装に対応するテストの配置・命名・実行環境をそろえ、準備と補助処理の重複・不足を直す
- 理由: 対応するテストを見つけやすくし、準備の複製や不要に重い実行環境を減らす
- 当てはまる条件: 実装の構成と配置規則が合わない、または準備処理や補助関数が複製されている
- 適用方法: 単体・結合・E2Eの配置を定め、混載を主題ごとに分け、準備・後始末を共有し、空きポート・有限の起動待ち・直接依存を使い、不足する主要処理のテストを補う
- 参照先: `github.com/ak110/pyfltr`の`AGENTS.md`と`tests/`、`github.com/ak110/glatasks`の`vitest.config.ts`と`app/tests/helpers/`
- 適用済みの見分け方: 配置から対象実装を引け、純粋関数をE2E環境なしで検証でき、共有の準備を使い、再配置後も既存の入力と期待値が維持される

## 変更前のcommitと比べるCIにベースコミットを渡す

- 項目ID: ci-select-base-for-change-comparison
- 実施日: 2026年11月
- 内容: 設定の廃止や移行の抜けを検出する検証に、イベントに合う比較元を渡す
- 理由: 現在の設定だけでは削除されたキーを列挙できず、浅いcheckoutでは比較元のコミットを読み取れない場合がある
- 当てはまる条件: 追加・削除を判定する検証をpull requestとpushの両方で使い、比較元の選択や取得をCIが保証していない
- 適用方法: pull requestはbase、pushは更新前のコミットを比較元として渡し、そのオブジェクトを取得する。
  履歴がない初回pushや比較元を解決できない場合の扱いも決め、通常の削除と比較不能を区別する
- 参照先: `github.com/ak110/dotfiles` の `.github/workflows/python-lint.yaml`、比較元を決める `scripts/ci_scope.py`、`scripts/check_managed_claude_settings_removals.py`
- 適用済みの見分け方: CIログにイベント別の比較元と判定結果が残り、比較元を取得できないときに比較が成功したと表示しない

## 同じツリーの検証結果を昇格先で使う

- 項目ID: reuse-green-ci-for-identical-tree
- 実施日: 2026年11月
- 内容: リリース先への反映が検証元と同じツリーなら、成功した検証を使い、同じCIジョブを繰り返さない
- 理由: コミットIDだけが異なる昇格で、同じ入力の検証を繰り返さない
- 当てはまる条件: 検証を終えたブランチからリリース用ブランチへ同じツリーを反映し、両方で同じCIジョブを実行する
- 適用方法: 正規のワークフローで全必須ジョブと分割が成功した結果だけを使う。
  ツリー、検証条件、必要な結果のいずれかを確認できない場合は検証を実行する
- 参照先: `github.com/ak110/dotfiles` の `.github/workflows/ci.yaml`、`scripts/ci_owner.py` とコミット `9b1ac0e62`
- 適用済みの見分け方: 同じツリーの成功時にだけ昇格先のCIジョブを省き、失敗・未実行・ツリー差分がある入力では昇格先で検証する

## 公開配布物にビルド来歴の証明を付ける

- 項目ID: release-artifact-build-provenance
- 実施日: 2026年11月
- 内容: 公開する配布物に、署名したworkflowとビルド元を検証できる来歴証明を付ける
- 理由: 配布物を入手した人が、その配布物を作ったworkflowとソースコミットを確かめられるようにする
- 当てはまる条件: 公開リポジトリのGitHub ActionsがReleaseの添付ファイル、PyPIの配布物、またはコンテナーイメージを公開する
- 適用方法: pyfltrの推奨ガイドに沿って、公開時に配布物へ証明を付ける
- 参照先: `github.com/ak110/pyfltr` の `docs/guide/recommended.md` のビルド来歴証明の節
- 適用済みの見分け方: 配布物を、案内にある署名workflowとソースコミットを指定して検証できる

## 形式検証の記録と対象の一致を確かめる

- 項目ID: verification-skill-digest-sync
- 実施日: 2026年11月
- 内容: 形式検証スキルのfrontmatterに `verifies` と `verified-digest` を記録し、CIとコミット時に対象ファイルの変更を検出する
- 理由: 検証スキルが古い実装を記述したまま正常終了する状態を放置しない
- 当てはまる条件: glatasksなど、追跡対象のコードに対する形式検証スキルを持つプロジェクト。
  検証スキルを作る場合も対象。
  既存のCIが、対象ファイルの変更ごとに実コードを直接動かして必要な性質と状態への到達を検証し、その結果をCIのrunに残す検証（総当たり試験など）は、`verifies`と`verified-digest`の記録を要しないため対象外とする。
  手動の検証やモデルによる検証など、変更ごとに再実行されない検証には適用する
- 適用方法: `verification-sync`を含むpyfltrへ更新する。
  対象ファイルを `verifies` に指定し、スキルに従って検証を実行してから `pyfltr verification-sync --update <SKILL.md>` を実行する。
  CIは作業ツリー、コミット時はGit indexを対象とする
- 参照先: `github.com/ak110/pyfltr` の `docs/guide/usage.md`「サブコマンド: verification-sync」と `docs/guide/recommended.md`「形式検証の記録」
- 適用済みの見分け方: 記録を変えず対象だけ変更すると既存のCIやコミット時のチェックで失敗し、検証を再実行して記録と対象をそろえると成功する

## PRで依存の既知の脆弱性を検知する

- 項目ID: pr-dependency-review
- 実施日: 2026年11月
- 内容: PRで`GitHub Dependency Review`を実行し、依存定義の変更が持ち込む既知の脆弱性を検知する
- 理由: 依存の脆弱性を定期監査より前の、取り込みの時点で見つける
- 当てはまる条件: 依存グラフが認識する依存定義を持つ公開リポジトリ（pyfltr、glatasks、gv、lc）
- 適用方法: [PRの依存差分チェック](../../operate-ak110-projects/SKILL.md#prの依存差分チェック)の共通方式とリポジトリ別の対象に沿って検知を導入する（マージ遮断による運用停止を防ぐためルールセットは新設せず検知ジョブとして置く）
- 参照先: [PRの依存差分チェック](../../operate-ak110-projects/SKILL.md#prの依存差分チェック)
- 適用済みの見分け方: 対象の依存定義を変えたPRで比較結果に変更が現れ、比較データを取得できない場合にジョブが成功しない

## 形式検証が空虚に成功していないことを確かめる

- 項目ID: verification-check-reachability
- 実施日: 2026年12月
- 内容: 総当たり試験かモデルチェッカーのスキルで、性質を安全性と活性に分け、要求上到達すべき状態と操作に実際に届いたことを確かめる
- 理由: 対象の状態に届かない検証は、性質を破る変更があっても成功し続ける
- 当てはまる条件: 順序や入力を列挙する総当たり試験、モデルチェッカー、シミュレーションのスキルを持つ
- 適用方法: 活性（いつか起きる）を主張する性質は時相の性質を網羅で確かめるか未確認として書き、正常な操作や競合などの到達を検証の出力で報告する
- 参照先: `github.com/ak110/dotfiles`の`agent-basics/skills/formal-verification/references/build-check.md`と`.claude/skills/git-sync-interleavings/SKILL.md`
- 適用済みの見分け方: 要求した各状態・操作への到達が結果で確かめられ、要求した競合の到達回数が0なら未到達と分かる。
  活性の主張は網羅検証の結果か未確認の範囲として書かれている

## GitHub Actionsのイベントの値をrunへ直接展開しない

- 項目ID: github-actions-untrusted-input-via-env
- 実施日: 2026年12月
- 内容: `${{ github.event.* }}`などの値を`run:`のスクリプトへ直接埋め込まず、`env:`で受けて引用付きの環境変数で参照する
- 理由: 入力値がシェルの構文として解釈され、任意のコマンドが実行されるのを防ぐ
- 当てはまる条件: workflowの`run:`が、イベント、PRなどを通じて外部から渡る値を受け取る
- 適用方法:
  - 値を`env:`の変数へ移し、`run:`では`"$VAR"`で参照する
  - `case`の分岐や`echo`の表示も同じ形にする
- 参照先: `github.com/ak110/dotfiles`の`agent-basics/skills/coding-standards/references/github-actions.md`
- 適用済みの見分け方: 式が参照する値の出所を確かめ、信頼できない値は`run:`に直接展開されず、`env:`に渡してシェルで引用する

## pyfltrとpytilpackを新しい配布名で取得する

- 項目ID: pyfltr2-pytilpack2-distributions
- 実施日: 2026年12月
- 内容: パッケージの取得には`pyfltr2`・`pytilpack2`を使い、コマンド名とimport名は変えない
- 理由: コマンド名をそのまま配布名にすると更新の止まった版を取得する
- 当てはまる条件: 依存定義、CI、フック、開発用のタスクや文書でいずれかのパッケージを取得する
- 適用方法: 依存定義と導入例の配布名を直し、`uvx`では`--from pyfltr2 pyfltr`のように配布名とコマンド名を分ける。
  公開待機の除外指定があれば配布名を合わせる
- 参照先: `github.com/ak110/pyfltr`の`docs/guide/getting-started.md`
- 適用済みの見分け方: 取得先と除外指定が新しい配布名で、従来のコマンド名とimport名で利用できる
