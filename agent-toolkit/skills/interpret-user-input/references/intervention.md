# ユーザー介入と確認の判定

振り返りの介入分析で除外できる区分と記録すべき根拠を示す（条件は`agent-toolkit:interpret-user-input/SKILL.md`「ユーザー介入と確認の判定」）。

| 区分 | 記録する根拠 |
| --- | --- |
| `single-inquiry` | 単発照会である発話本文 |
| `non-changing-request` | 判断を変えない追加要求であることを示す箇所 |
| `unexplained-refusal` | 理由のない拒否・中断を示す直後発話または無発話 |
| `credential-report` | 資格情報の発見位置と報告UWI（秘匿値は書かない） |
| `necessary-confirmation` | ユーザー固有値または新規具体化した外部仕様の確認根拠 |
