---
name: write-plan
user-invocable: false
description: >
  複数WIやレーン作業で処理対象WI一覧（計画）を作る・更新する時、および未詳細化AWIを詳細化する時に使う。
---

# 計画の作成

## 目的

複数WIを束ねる作業や`process-wi`レーン作業で対象WI一覧を整理し、未詳細化AWIの要件・完成条件を着手前に明確化する。
単一AWIの即時実装や小変更では計画ファイルの作成は任意であり、AWI本文または原文を直接基準として実装・実行レビューまで完遂してよい。

## 主な手順

### 処理対象WI一覧を作る条件

- **作成する場面**: 複数WIをまとめて追跡する場面や設計の整理が要る場面では`atk run-script wi-processing-list-create`で処理対象WI一覧を作る。
  書式は`agent-toolkit:write-plan/references/plan-format.md`を参照する。
- **省略できる場面**: 単一AWIの`implement`や協調モードの小変更では、計画ファイルや計画メタ情報を作らずAWI本文（または原文要求）だけで実装・`exec-review`・公開まで進めてよい。

### 詳細化と方針確認

- 方針の根拠に指定された外部資料は、案を作る前に`agent-basics:fetch-sources`で本文を確かめる。
  本文を取得できなければ、例や見出しだけで判断せず、別の取得手段と残る記録で補う。
  それでも足りない時だけ、資料が必要な作業を止めてユーザーに提供を依頼する。
- 方針確認の対象のAWI（`agent-toolkit:draft-wi/references/awi-specification.md`「方針確認の印」）は、詳細化・実装の前に既存の合意を確かめる。
  未合意なら、`agent-toolkit:confirm-with-user/references/presentation.md`「手段の選択」の方針確認UWIで変更・対象外・補った前提も示し、UWIをAWIの`depends_on`へ加える。
  選択肢は「この方針で進めて」「直してほしい点がある」とし、最新のユーザー回答で合意を確かめる。
  異論や方針変更があれば同じスレッドで改訂案を確かめ直す。
- 未詳細化のAWIは現物調査（不具合は`agent-basics:bugfix`）のうえ`atk wi edit <ファイル名> --body-file <原稿> --detail`で更新する。
  保存前の独立検収は`agent-toolkit:draft-wi/SKILL.md`「直接起草と独立した検収の選択」で決める。
- 元AWIがあれば回答をそこへ反映し、重複起票しない。
- GLATasksの方針確認など回答後に新規起票する場合は、レーン担当が調査の添付と回答から宛先ごとにAWIを作り、そのinboxへ投入する。
  `confirm_plan`を付けず、`proposal_id`を`answer/<UWIのファイル名>`（複数なら末尾に`/<連番>`）として重複を防ぐ。

計画前に、全作業が成功しても目的に届かない例を探し、足りない対応を補う。
方針案は`agent-toolkit:draft-wi/references/draft-uwi.md`「載せる情報」（画面の配置を変える時の試作を含む）に従い、変える部分と変えない部分、理由を会話の文章で示す。

### 進め方

#### 名前と保存の契機

1. 計画を作る時は`agent-toolkit:write-plan/references/plan-format.md`「初回起草の雛形」の原稿を用意する。
   その原稿で`atk run-script wi-processing-list-create -- --main-source <原稿> --name <名称> --work-dir <対象リポジトリ>`を実行する。
2. 実装・検証・`agent-toolkit:exec-review`の収束後、作成した計画ファイルがある場合は`atk wi-processing-lists commit <一覧絶対パス>`で保存する。

## 注意点

### 計画の互換と復元

`atk serve`等で既存の保存済み計画や付属記録を閲覧できるよう、`wi-processing-lists`のfrontmatter＋H1形式（および自由形式の計画文書）の互換を保つ。

- **復元・巻き戻し型の変更**: 過去の仕様へ戻す変更や既存機構を撤去する変更では、`git log`/`git blame`で当初防いでいた害を確かめ、実害のある安全保護を壊さない範囲と旧回避策の同時整理を明記する。
