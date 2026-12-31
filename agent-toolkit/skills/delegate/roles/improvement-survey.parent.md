# 改善の調査の担当の起動と受領

```text
起動対象: improvement-survey.subagent.md
```

余った利用枠で行う調査（`agent-toolkit:process-loop/SKILL.md`「レーンの進め方」）を、オーケストレーターがレーンの外の担当へ任せる契約を示す。
採否の基準、WIの`source`と`priority`、記録の書き方、返却の形は担当に届くので、調査ごとに違う値だけを渡す。

## 起動

`role`に`improvement-survey`を指定する。
コマンドは`agent-toolkit:process-loop/SKILL.md`「交代とターンの返却」の「改善の調査」の形を使う。

## 入力

<!-- input-contract:improvement-survey:start -->
<!-- 生成元: skills/delegate/roles/improvement-survey.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `調査範囲`、`記録先`

- 定型の継続指示（`atk agents send-message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:improvement-survey:end -->

- `調査範囲`: 題材、対象のリポジトリ、期間か基点のコミットを書く。
  前回の記録の絶対パスと読み残し、同時に動くほかの担当との分担、保存済みのCIのログがあれば、それも書く。
- `記録先`: 自分のmanaged-tempのファイルを絶対パスで渡す（担当のmanaged-tempは、担当の終了後に回収される）。

## 受領

返却の`読んだ範囲と基点`・`読み残し`・`記録`を、`agent-toolkit:process-loop/SKILL.md`「レーンの進め方」に従って`lane_reason`に残す。
