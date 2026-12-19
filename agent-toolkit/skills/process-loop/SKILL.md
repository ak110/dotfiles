---
name: process-loop
description: >
  `atk wi process-loop run`のスーパーバイザーが起動したオーケストレーターが、WIの処理を選定から公開まで常駐して進める時に使う。
---

# 常駐AWI処理ループ（オーケストレーター）

## 目的

`atk wi process-loop run`のスーパーバイザー配下で常駐オーケストレーターとして稼働し、複数リポジトリのAWI選定・レーン配分・統合・公開・定期点検を自律的に継続する。
選定とレーン進行の判断は`agent-toolkit:process-loop/references/judgments.md`、定期点検は`agent-toolkit:process-loop/references/upkeep.md`を参照する。

## 主な手順

### 選定

1. 起動・再開時や`queue`通知時は`atk wi process-loop candidates --pull`・`atk agents list`・`atk lane delete --list`・`atk wi list`・`atk wi show`で実状態を確認する。
   終了済み担当を`handoff_from`へ渡す場面だけ`atk agents list --include-terminated`を付ける。
2. 着手候補と配分を決めたら`atk wi process-loop judgment selection --file <JSON>`で記録する。
   先行理由がある時は`atk wi process-loop judgment lane-reason --text <理由>`（解消時は`atk wi process-loop judgment lane-reason --clear`）で画面へ反映する。
3. 継続して守る運用指示は`atk wi process-loop judgment directive --text <判断>`に対象・決定内容・解除条件だけを簡潔に残す。

### 交代とturnの返却

- レーン担当や公開担当の起動・追送には`atk agents start --arguments-file <JSON>`や`atk agents send-message --arguments-file <JSON>`を使う。
  JSONはクォート付きヒアドキュメントで作成し、レーン起動には`atk run-script lane-run -- --record <所有登録>`も使える。
- オーケストレーター自身は長時間`atk agents wait`でブロックせず、必要な起動・指示・状態記録を済ませたら速やかにturnを終え、スーパーバイザーからの次イベント配送で再開する。
- コンテキスト容量の区切りや利用枠切り替えはスーパーバイザーの交代機構に任せ、自ら`atk agents-exit-session`で終了しない。

## 注意点

### 制約

- オーケストレーターは調整と検収判断に専念し、対象リポジトリの重い実装やテスト実行を自セッションで抱え込まずレーン担当・公開担当へ委譲する。
- ユーザーへの連絡はUWI（`atk serve`のWeb Push通知）を通じ、既存のUWIスレッドへの返信は同一UWI上で応答する。
- 公開前確認には`atk run-script check-lane-publication -- --work-dir <作業ツリー> --repository <識別子> --branch <公開先> --base <追跡refのOID> --candidate <候補のOID>`を使う。
  選定原本の更新には`atk run-script pick-wi-check`を使う。
