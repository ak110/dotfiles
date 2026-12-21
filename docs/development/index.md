# 開発者向けガイド

本リポジトリ自体の開発に関するドキュメントである。
開発の手順と構成、記録の索引、検証と判定の記録の順に並べる。
索引を現行・理由・経緯の入口に組み替える案を試して採らなかった記録は、[規範の試行の監査記録](audit-records-norm-trials.md)の「docs/development/index.md：開発者向けガイド：2026-12-06」にある。

## 開発

- [docs/development/development.md](development.md): 開発環境セットアップ・コマンド・サプライチェーン攻撃対策・リリース手順・rulesetの更新手順
- [docs/development/architecture.md](architecture.md): 対象環境の決定、スクリプト配置・`bin/`・ホーム設定を変える時の確認、bash補完、元データとコピーの区別、Python依存環境の共有
- [docs/development/operations.md](operations.md): 運用機能の手順と、設定値の理由・外部の観測
- [docs/development/commit-types.md](commit-types.md): コミットメッセージのtypeの判定例
- [docs/development/internals.md](internals.md): 実装者向けの内部仕様（agents_serverの共有状態、セッション状態とフラグ、委譲先の調査手順、環境変数）の索引
- [docs/development/delegation-maintenance.md](delegation-maintenance.md): 委譲の仕組みを保守する人だけが使う事実（OpenCodeのターン起動）
- [docs/development/read-triggers-contract.md](read-triggers-contract.md): エージェント向け文書の読込表と、委譲先の起動の本文へ資料の全文を入れる配送の契約

## 記録の索引

- [docs/development/design.md](design.md): 機構の設計記録の索引。
  主題別の本文から目的・構造の理由・知識境界・却下案を読む
- [docs/development/concepts.md](concepts.md): ユーザーが決めた目的・要件・選好・認可。
  運用と実行環境の決定は分冊[concepts-operations.md](concepts-operations.md)にある
- 障害と撤去した仕組みの経緯は、是正・撤去のcommit本文に`再発:`・`撤去:`の行で残し、`git log -i -E --grep=<働きを表す語>`で引く。
  2026年11月22日に障害事例集（`incidents*.md`）と撤去管理表（`removed-mechanisms*.md`）を削除した。
  本文中の「削除前の障害事例集」「削除前の撤去管理表」は、削除したコミットの親コミット時点の資料を指す。
  そのcommitを`git log -1 --format=%H --diff-filter=D -- docs/development/incidents.md`で得て、`git show <commit>^:docs/development/<ファイル名>`で読む。
  新しい仕組みを加える前に照合する

## 検証と判定の記録

- [docs/development/audit-records.md](audit-records.md): 規範の条文とそれを実装するコードが根拠とする、実際に検証した日付・バージョン・再検証手段
