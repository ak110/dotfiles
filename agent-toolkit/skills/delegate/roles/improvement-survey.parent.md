# 改善の調査の担当の起動と受領

```text
起動対象: improvement-survey.subagent.md
```

余った利用枠で行う調査（`agent-toolkit:process-loop/SKILL.md`「レーンの進め方」）を、オーケストレーターがレーンの外の担当へ任せる契約を示す。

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

値の決め方は、`agent-toolkit:process-loop/SKILL.md`「交代とターンの返却」の「改善の調査」にある。

## 受領

終わった調査の返却（`読んだ範囲と基点`・`読み残し`・`記録`）は担当のDBに30日残るため、`lane_reason`や別のファイルへ書き写さない。
`オーケストレーターの処置が要る事項`があれば同じターンで処置する。
