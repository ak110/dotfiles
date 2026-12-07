# 独立投入の入力例

各項目の必須性と制約はdraft-wi本文「入力と受付票」にある。

```json
{
  "request_id": "fix-login-timeout-1",
  "target_repo": "github.com/example/repository",
  "source": "<起票経路の識別子>",
  "origin": {"kind": "human", "text": "<逐語原文>"},
  "requirements": ["<確定要件>"],
  "observations": [],
  "evidence": ["<証拠本文>"],
  "update_targets": ["新規のみ。既存項目の更新と保留は無い"]
}
```
