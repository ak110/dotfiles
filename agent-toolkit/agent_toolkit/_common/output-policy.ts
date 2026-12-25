const outputPolicy = {
  "omit_defaults": true,
  "guidance": {
    "wi_queue": {
      "full": "`agent-toolkit:process-wi/SKILL.md`「処理中の取り込みと追加」に従って選定へ加えるかを判断してください。",
      "short": "前回と同じ手順で選定へ加えるかを判断してください。"
    },
    "send": {
      "full": "送信済み。作業が残っていれば続けてください。最後は通常のテキストで回答し、全作業の完了報告は kind: completion で送ってください。",
      "short": "送信済み。"
    },
    "review_receipt": {
      "full": "レビュー結果を受領しました。採否を確定する前に`agent-basics:review-standards`を起動し、`agent-basics:reviewee-standards/SKILL.md`「レビューイーの採否と修正」に従ってください。見送りの根拠にする場合は、合意を示すユーザー発話を特定してください。",
      "short": "結果と根拠を照合し、指摘の採否を確定してください。"
    },
    "reader_fit_receipt": {
      "full": "読者別探索の結果を受領しました。採否を確定する前に`agent-basics:review-standards`を起動し、`reader-fit-review.parent.md`「受領」に従ってください。",
      "short": "結果と根拠を照合し、指摘の採否を確定してください。"
    },
    "lane_receipt": {
      "full": "`agent-toolkit:process-wi/SKILL.md`「進行の観測」を読み、担当の結論が原要求・証拠・現行の方針に合うか確かめてから受理・報告する。",
      "short": "担当の結論を原要求・証拠・方針と照合してください。"
    },
    "wait_improvement": {
      "full": "`気付いた改善点:`は「受領後の扱い」に従い、委譲先は上流へ中継し、メインは自分で処置を決めてください。",
      "short": "改善点は、委譲先は上流へ中継し、メインは自分で処置を決めてください。"
    },
    "finalized_wait": {
      "full": "これは再開したturnの結果ではなく待機表明。`atk agents show`で現在のturnと待機対象の状態を確かめる",
      "short": null
    },
    "unobserved_children": {
      "full": "この委譲先が起動した担当が残っている: {children}。`atk agents send-message`で元の委譲先に、終わった担当の結果は`atk agents wait`で受け取り、動いている担当は待つか止めて、失敗と`気付いた改善点:`まで処置して返すよう依頼する。委譲先を続けられない時だけ、`atk agents transfer-ownership --predecessor-session-id {parent}`で引き取って自分で処置する",
      "short": null
    },
    "unobserved_children_names": {
      "full": "この委譲先が起動した担当が残っている: {children}",
      "short": null
    },
    "search_options": {
      "full": "`{label}`のオプション終端`--`の後ろにオプション（{options}）がある。`--`の後ろは全てデータとして扱われるため、これらはパスとして解釈され、存在しないパスとして失敗するか、エラーを出力せずに結果を限定する。\nそのコマンド自身のオプションを`--`より前へ移し、`--`の後ろには検索パターンとパスだけを置いて再実行してください。`-`で始まるパスを渡す場合は`./`を前置してください。",
      "short": "`{label}`の`--`より後ろにオプションが{count}件あります（{options}）。\nそれらを`--`より前へ移してください。`-`で始まるパスには`./`を前置してください。"
    }
  },
  "acceptance": {
    "send_first": {
      "max_chars": 90,
      "includes": [
        "送信済み",
        "作業が残っていれば続けてください",
        "最後は通常のテキストで回答",
        "kind: completion"
      ],
      "excludes": ["…"]
    },
    "send_repeat": {
      "max_chars": 25,
      "includes": [
        "送信済み"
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
        "逐語",
        "転記"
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
        "process-wi/SKILL.md",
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
        "process-wi/SKILL.md"
      ]
    }
  }
};

export default outputPolicy;

export type GuidanceSubjects = Record<string, string[]>;

export function guidanceText(subjects: GuidanceSubjects, subject: string, name: keyof typeof outputPolicy.guidance) {
  const entry = outputPolicy.guidance[name];
  const names = subjects[subject];
  const first = !(Array.isArray(names) && names.includes(name));
  return { text: first ? entry.full : entry.short ?? entry.full, first };
}

export function recordGuidance(subjects: GuidanceSubjects, subject: string, name: keyof typeof outputPolicy.guidance): GuidanceSubjects {
  const names = subjects[subject];
  return { ...subjects, [subject]: [...new Set([...(Array.isArray(names) ? names : []), name])] };
}
