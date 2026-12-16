---
name: backend-coding-standards
user-invocable: false
description: >
  Python（pytest・静的解析の抑制を含む）、pytilpack（`import pytilpack`・API・CLI・汎用処理の新規実装）、
  SQLAlchemy、Rust、C#のコードとテストを書く・直す・レビューする時に使う。
---

# Python・Rust・C#のコード基準

このスキルは、`agent-basics:coding-standards`から分割したPython・pytilpack・SQLAlchemy・Rust・C#固有のコード基準を保持する。
共通の実装基準・ファイル編集・文字の扱いは`agent-basics:coding-standards`を参照する。

## 対象別の参照資料

| 対象 | 読む時点 | 参照資料 |
| --- | --- | --- |
| Python（pytest、静的解析の抑制を含む） | Pythonのコード・テスト・CLIを書く・直す時、静的解析の診断を抑える時 | `agent-basics:backend-coding-standards/references/python.md` |
| SQLAlchemy | SQLAlchemyで問い合わせや属性の更新を書く・直す時 | `agent-basics:backend-coding-standards/references/sqlalchemy.md` |
| Rust | Rustのコードとテストを書く・直す時 | `agent-basics:backend-coding-standards/references/rust.md` |
| C# | C#のコードとテストを書く・直す時 | `agent-basics:backend-coding-standards/references/csharp.md` |

## pytilpack

仕様と用例は`agent-basics:backend-coding-standards/references/pytilpack.md`にある。

モジュール・CLI・API・extrasを調べるときは、公開索引とガイドの一覧で候補とextrasを選び、詳細は利用バージョンのソースで確かめる。
資料が取得できなければバージョンとAPIを未確認として残し、CLIを操作できなければ資料に基づく説明に限る。

### 汎用処理を自作する前の確認

依存しているプロジェクトでリトライ、キャッシュ、日時・パス・JSONの補助など他でも使える処理を新規に書く前は、索引から既存機能を調べる。
編集するファイルのimportや新規・既存は問わず、依存していないプロジェクトにはこの確認のために導入しない。
該当機能があれば使い、必要なextrasを依存に加える。
なければプロジェクト内へ実装して続け、完了報告に「pytilpackになかった汎用処理」の項を設けて、処理の内容と実装した場所をユーザーへ伝える。
導入は`uv add pytilpack`を使い、外部ライブラリ向けの機能にはextrasを指定する。
