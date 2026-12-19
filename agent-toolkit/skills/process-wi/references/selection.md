# 選定とレーン配分

処理可能なAWIの抽出、競合のないレーン分割、所有登録の準備手順を定める。

## 選定

- 候補は`atk wi list --help`の選定例に従って取得し、選定原本の生成・追加・再開・移管は`atk run-script pick-wi-check`で更新する。
- 上流依存が未解消の項目は`atk wi set-dependencies`と`atk wi return-to-inbox`で差し戻し、リポジトリ移動済みの項目は`atk wi edit`で`target_repo`を更新してから候補へ含める。

## レーン分けと配分

- 同一ファイル群・共通スキーマ・生成物を触るAWIは競合防止のため同一レーンへ束ね、独立に検証できるAWIだけを別レーンへ配分する。
- 優先順序や先行着手の判断理由は必要に応じ`atk wi process-loop judgment lane-reason`へ簡潔に残す。

## レーンの準備

- レーンごとに独立した作業用worktreeとbranchを用意し、`所有登録`（`lane-run`または`pick-wi-check`の出力）と`引き継ぎ記録先`を揃えてレーン担当へ渡す。
