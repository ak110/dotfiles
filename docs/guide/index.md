# 利用者向けガイド

## 全体の流れ

```mermaid
flowchart LR
  U["あなた"] -->|"会話・atk serve・CLI"| AWI["AWI（作業の依頼）"]
  AWI --> P["process-loopかprocess-wiが実装・検証・レビュー"]
  P --> M["取り込みと公開"]
  P -->|"判断が要る時"| UWI["UWI（質問と報告）"]
  UWI -->|"あなたの回答"| P
  M -->|"終了報告"| UWI
```

## 始める

| 目的 | ページ |
| --- | --- |
| 端末・claude.ai・クラウドへ導入して更新する | [導入と更新](installation.md) |
| 初めて使う時の最初の操作を確かめる | [最初の操作](../../agent-toolkit/README.md#最初の操作) |

## 毎日使う

| 目的 | ページ |
| --- | --- |
| 作業を頼み、AWIを登録してUWIに答える | [作業の頼み方と回答](requests.md)（[AWIを登録する](requests.md#awiを登録する) / [UWIに答える](requests.md#uwiに答える)） |
| 頼み方を選ぶ、定期実行する、同期する | [頼み方を選ぶ](requests.md#頼み方を選ぶ) / [定期的に実行する](requests.md#定期的に実行する) / [ほかの端末と同期する](requests.md#ほかの端末と同期する) |
| process-loopを常駐させて自動処理する | [process-loop](process-loop.md)（[始める](process-loop.md#始める) / [指示を伝える](process-loop.md#指示を伝える) / [止める](process-loop.md#止める)） |
| 利用枠、工程別モデル、同時実行数を変える | [利用枠とモデル](usage-models.md) |

## 設定する

| 目的 | ページ |
| --- | --- |
| 設定の優先順、共有設定、リポジトリ、外部連携、自動実行を整える | [設定と共有](settings.md) |
| 接続の使い分け、従量課金の一時許可、Gemini APIを扱う | [接続と費用](connections.md) |
| 画面を外から開き、パスキー認証や通知、二重暗号化を使う | [画面を外から使う](remote-access.md) |
| APIキーなどを伏せ、公開前に非公開の語を調べる | [伏せる値と公開前の語](secrets.md) |

## 環境ごと

| 目的 | ページ |
| --- | --- |
| CodexのAPI接続を登録して使う | [Codex](codex.md) |
| Claude CodeをランチャーやModsで使う | [Claude Code](claude-code-guide.md) |
| SSHの分割管理、公開直後のパッケージの回避、自分用の規範とスキル、Antigravity CLI、OpenCodeを使う | [dotfilesの任意設定](dotfiles-options.md) |
| 外部のAIからPCを操作する | [Desktop Commander](desktop-commander.md) |

## 資料

| 目的 | ページ |
| --- | --- |
| AIへの頼み方に役立つ分野別の用語を調べる | [用語の参考資料](ai-vocabulary-posts.md) |
| 品質スキルだけを使う | [agent-basics](../../agent-basics/README.md) |

## 設定画面から探す

| 分類 | ページ |
| --- | --- |
| 接続・利用枠 | [接続の使い分け](connections.md#接続の使い分け)、[利用枠](usage-models.md#利用枠) |
| 工程別モデル | [工程別モデル](usage-models.md#工程別モデル) |
| リポジトリ | [リポジトリ](settings.md#リポジトリ) |
| 外部連携 | [外部連携](settings.md#外部連携)、[外部情報の調査でXを読む](settings.md#外部情報の調査でxを読む) |
| 自動実行 | [週次・自動実行](settings.md#週次自動実行)、[常駐させる](process-loop.md#常駐させる)、[ログの点検を足す](process-loop.md#ログの点検を足す) |
| 秘匿値 | [伏せる値を足す](secrets.md#伏せる値を足す)、[公開前に非公開の語を調べる](secrets.md#公開前に非公開の語を調べる) |
| atk serve | [画面を開く](remote-access.md#画面を開く) |
| 環境 | [設定の優先順](settings.md#設定の優先順) |
| 一時指定 | [従量課金を一時的に許可する](connections.md#従量課金を一時的に許可する) |
