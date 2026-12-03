export default {
  "suppress_repeats": true,
  "omit_defaults": true,
  "full_guidance_once": true,
  "search_guidance": "{operation}の前に、スキル`{skill}`を起動してください。",
  "wait_improvement_guidance": "`気付いた改善点:`は送達成功記録と比べ、未送達・新しい観測を「受領後の扱い」に従って転記してください。",
  "send_guidance": "送信済み。作業が残っていれば続けてください。最後は通常のテキストで回答し、送った本文は繰り返さないでください。",
  "send_repeat": "送信済み。本文は再掲しないでください。",
  "acceptance": {
    "search": {
      "max_chars": 120,
      "includes": [
        "agent-basics:search",
        "起動してください"
      ],
      "excludes": []
    },
    "search_repeat": {
      "max_chars": 0,
      "includes": [],
      "excludes": []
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
    "wi_progress_first": {
      "max_chars": 155,
      "includes": [
        "処理可能な新着WI",
        "計1件",
        "--category new_wi"
      ],
      "excludes": [
        "merge_branch: なし"
      ]
    },
    "answered_uwi_repeat": {
      "max_chars": 600,
      "includes": [
        "回答済みで未着手のUWI: 1件",
        "20261123-145959-001.md",
        "--category answered_uwi"
      ],
      "excludes": ["処理可能な新着WI"]
    },
    "wi_progress_repeat": {
      "max_chars": 30,
      "includes": [
        "処理可能な新着WI",
        "計1件"
      ],
      "excludes": [
        "source:",
        "--category new_wi"
      ]
    }
  }
};
