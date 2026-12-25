# 設計記録の索引

機構の目的、構造の理由、知識境界と却下した代替案を、主題別の本文から選んで読むための索引である。
ユーザーが決めた目的・要件・選好・認可は[concepts.md](concepts.md)、障害の経緯はcommit本文にある。
実行時に適用する規範は現行のスキルと手順書が定め、設計記録はその背景と構造の理由を保持する。
既存の主題の記録は対応する本文の節へ反映し、反映後もその節が1つの主題に答え、置き換えた記述が現行の記述と区別される構成に保つ。
独立した新しい主題は主題別の本文へ置き、本索引の対応表へ行を追加する。
各節の見出しと機構の詳細は主題別の本文で読み、本索引には節の一覧や本文を複製しない。

| 主題 | 対象と役割 | 記録本文 |
| --- | --- | --- |
| 品質基準と作業運用の分離 | agent-basicsの品質スキルとagent-toolkitの運用の分離の理由 | [design-hosts.md](design-hosts.md#品質基準と作業運用のプラグイン分離) |
| WIキューと要求本文 | WIは依頼・確認を記録する項目。AWIはエージェントが処理する作業項目で、キューは項目の状態と順序を管理する。保存と同期、状態と依存、一覧、一括取り込み、原因分析の節、起草の分担を扱う | [design-wi.md](design-wi.md) |
| 継続処理の起動・隔離・制御 | process-loopは作業項目の処理を繰り返し起動する機構。オーケストレーター（LLM）とスーパーバイザーの分担、起こし方、交代、伝言、監査役、画面を扱う | [design-process-loop.md](design-process-loop.md) |
| 委譲サーバーの構造・公開ツール・エンジン | agents_serverは別のエージェントへ作業を委譲するサーバー。MCPと`atk agents`の構成、担当ごとのプロセス、更新の前から残る管理サービスの扱い、backend、公開ツール、識別子と所有、委譲先へ渡す指示、エンジン別の利用枠・起動・配布を扱う | [agents_serverの設計](design-agents-server.md)、[エンジン別の設計](design-agents-server-engines.md)、[製品・席種別の利用枠とリセット権の仕様](design-usage-vendor-rules.md) |
| 委譲先の稼働状態・起動診断・通知 | 委譲先の状態ファイル、結果の回収と保留・自動再開、statusline、接続選択とAPI失敗・利用上限の待機、引き継ぎ起動、起動前確認、上り通知を扱う | [委譲先の実行時の状態と回復](design-agents-server-runtime.md) |
| 現行の目的・要求と残工程 | 追加指示を現行の作業契約へ統合し、工程境界の再読と委譲先の記録を接続する | [design-work-contract.md](design-work-contract.md) |
| 委譲の契約・起動・継続 | 委譲の共通契約、委譲プロンプトと役割文書、起動と分担、プロセス所有と即時通知、担当間の知識境界、継続と待機、多段工程の引き継ぎ記録を扱う | [design-delegation.md](design-delegation.md) |
| 担当の責務と工程間の知識境界 | 選定・実装・統合の担当間で、入力と結果を渡す境界。レーンは並行して作業する担当単位。選定、レーンの配分と統合、処理中の追加と不良、工程別モデル、待機と終了を扱う | [委譲の設計](design-delegation.md)、[選定とレーン](design-lanes.md)、[公開後の確認](design-release.md#公開後の確認) |
| ホスト間の規範配置と適用境界 | Claude Code・Codexなどの実行ホストへ、エージェントの指示を配置して適用する仕組み。pluginの生成物と導入、認証情報の扱い、規範の集約先と参照方向を扱う | [design-hosts.md](design-hosts.md) |
| 振り返り・知見集約 | review-sessionは作業終了時の振り返り。候補の抽出、完了報告との関係、採用済み対策の効果確認、AWIなどから得た知見の集約、手動の費用指標を扱う | [design-session-review.md](design-session-review.md) |
| 計画と実行レビューへの受け渡し | 処理対象WIの一覧の中身と保存、実行レビューへ渡す要求と認可、複数レーンの統合を扱う | [design-planning.md](design-planning.md) |
| レビューと検収 | 実行レビューとUI/UXレビュー、レビュー指摘管理表、完成条件の判定、レビューイーの判断、原因分析の形、自動コードレビューの監査を扱う | [design-review.md](design-review.md) |
| フックの責務・通知・セッション状態 | hookはエージェントの操作前後などに自動で起動する処理。責務境界、遮断・警告の存廃判定、Stopフック、通知の整形、複数ホスト向けの配布、イベントごとの個別設計、進捗のセルフチェック通知、セッション状態の共有を扱う。フックごとのホストの対応は別の一覧に置く | [design-hooks.md](design-hooks.md)、[フックのホスト対応](design-hooks-hosts.md) |
| 一時成果物とキューリポジトリの回復 | managed-tempは一時成果物の管理領域。MQはWIキューの管理層で、項目を保存するGitリポジトリの分岐回復、配布物の保持実体の共有、レーン資源と試行用worktreeの回収を扱う | [一時成果物・保持実体・レーン資源とキューリポジトリの回復](design-storage.md) |
| Windowsの昇格と状態の権限 | 同じユーザーの昇格したプロセスと非昇格のプロセスが共有する状態ディレクトリの作成と従来の実装が設定したACLの修復、昇格した`update-dotfiles`での古い管理サービスの片付け、sshから非昇格で実行する`ssh-unelevated`を扱う | [design-windows-permissions.md](design-windows-permissions.md) |
| branch・CI所有権・公開・終了 | developは開発用、masterはリリース用のGit branch。CIは変更の自動検証。CIの実処理所有権、rulesetとマージ後の同期、公開と検証、公開状態の観測を含む公開工程を扱う | [配布とリリース・CI・公開工程](design-release.md) |
| CLIの入力・結果・公開境界 | atkはagent-toolkitのコマンド。CLIはコマンドラインからの呼び出し口。引数の拒否、結果行と出力の内容、次の操作、長い出力の保存、取り込みの排他、`atk status`、`atk run-skill`、一時的な通信失敗の再試行を扱う | [design-cli.md](design-cli.md) |
| 画面統合とセッション・計画一覧 | atk serveは作業状況や計画をブラウザーで確認する画面を提供するコマンド。画面の構成、SSEとサーバーの停止、SSH先のヘルパー、設定、WI画面、計画ファイル画面、セッション画面、画面のコンポーネントと作成・検収を扱う | [design-serve.md](design-serve.md)、[画面のコンポーネントと作成・検収](design-serve-ui.md) |
| 独自用語の処置 | agent-toolkitとagent-basicsが独自に定義・使用する用語の定義元、置換・統合・維持の処置と理由 | [design-terminology.md](design-terminology.md) |
| パッケージと検証環境の配置 | agent-toolkitのPythonパッケージとテスト環境の配置。pyfltrは整形・静的解析・テストをまとめて実行するツール | [パッケージと検証環境](design-packages.md)、[主要な流れの一覧とCIでの固定](design-golden-paths.md) |
| 公開前の性能回帰試験 | フック・管理サービス・atkコマンドの仕事量を規模を変えて数え、件数に見合わない増加・子孫の生成・単価の悪化を公開前のCIで止める。旧版5対照を含む。稼働中のホストの負荷を下げる作業で従う手順も持つ | [design-performance-regression.md](design-performance-regression.md) |

## 効率化の仕組みの棚卸し

ユーザーが要求・選択した方式は維持するか、同じ条件で仕組みの有無を比べた全体の所要時間で変更を決める。
ユーザーが方式を指定していない補助の仕組みで、効果を示せず不具合の報告があるものは、単純にするか撤去する。
