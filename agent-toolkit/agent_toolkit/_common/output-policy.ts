export default {
  "omit_defaults": true,
  "guidance": {
    "wi_queue": {
      "full": "`agent-toolkit:process-wi/references/orchestration.md`に従って選定へ加えるかを判断してください。",
      "short": "前回と同じ手順で選定へ加えるかを判断してください。"
    },
    "send": {
      "full": "送信済み。作業が残っていれば続けてください。最後は通常のテキストで回答し、送った本文は繰り返さないでください。",
      "short": "送信済み。本文は再掲しないでください。"
    }
  },
  "wait_improvement_guidance": "`気付いた改善点:`は送達成功記録と比べ、未送達・新しい観測を「受領後の扱い」に従って転記してください。",
  "acceptance": {
    "send_first": {
      "max_chars": 70,
      "includes": [
        "送信済み",
        "作業が残っていれば続けてください",
        "最後は通常のテキストで回答",
        "送った本文は繰り返さないでください"
      ],
      "excludes": ["…"]
    },
    "send_repeat": {
      "max_chars": 25,
      "includes": [
        "送信済み",
        "本文は再掲しないでください"
      ],
      "excludes": [
        "…",
        "通常のテキスト"
      ]
    },
    "wait_improvement": {
      "max_chars": 70,
      "includes": [
        "気付いた改善点",
        "受領後の扱い"
      ],
      "excludes": [
        "逐語"
      ]
    },
    "answered_uwi_repeat": {
      "max_chars": 600,
      "includes": [
        "回答済みで未着手のUWI: 1件",
        "20261123-145959-001.md",
        "--category answered_uwi"
      ],
      "excludes": [
        "処理可能な新着WI"
      ]
    },
    "wi_queue_first": {
      "max_chars": 260,
      "includes": [
        "処理可能な新着AWI 2件",
        "orchestration.md",
        "題名1",
        "題名2"
      ],
      "excludes": [
        "処理可能な新着AWI 20",
        "github.com/test/repo）、"
      ]
    },
    "wi_queue_repeat": {
      "max_chars": 110,
      "includes": [
        "処理可能な新着AWI 1件",
        "前回と同じ手順"
      ],
      "excludes": [
        "orchestration.md"
      ]
    }
  }
};
