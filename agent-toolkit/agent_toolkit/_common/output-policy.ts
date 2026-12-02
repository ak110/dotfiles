export default {
  "suppress_repeats": true,
  "show_total_with_delta": true,
  "omit_defaults": true,
  "full_guidance_once": true,
  "search_guidance": "{operation}の前に、スキル`{skill}`を起動してください。",
  "wait_improvement_guidance": "`気付いた改善点:`は送達成功記録と比べ、未送達・新しい観測を「受領後の扱い」に従って転記してください。",
  "send_guidance": "送信済み。作業を続けるか、最後の回答を通常のテキストで書く。送った本文は繰り返さない。",
  "send_repeat": "送信済み。続行か通常のテキストで終了。再掲しない。",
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
        "作業を続ける",
        "最後の回答を通常のテキスト",
        "送った本文は繰り返さない"
      ],
      "excludes": ["…"]
    },
    "send_repeat": {
      "max_chars": 25,
      "includes": [
        "送信済み",
        "続行",
        "通常のテキスト",
        "再掲しない"
      ],
      "excludes": [
        "…"
      ]
    },
    "wi_progress_first": {
      "max_chars": 150,
      "includes": [
        "処理可能な新着WI",
        "計1件",
        "source: implement"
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
        "source:"
      ]
    }
  }
};
