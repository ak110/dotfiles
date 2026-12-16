# 第三者素材の著作権・許諾表示

agent-toolkitへ取り込んだ第三者素材の原典、改変内容と許諾全文を示す。
第三者素材を追加・改訂する編集者は、配布物から許諾表示を取得できる状態を保つ。
パスはagent-toolkitルートからの相対パスである。
`skills/<スキル>/`（`SKILL.md`・`references/<資料>`）の形は、同じスキルの本文と資料の両方が取り込み先であることを示す。

## pstack

- 原典: [cursor/plugins](https://github.com/cursor/plugins/tree/bf0c7cd80abdbf7fe47b634978a7d1b4071f71a7/pstack)の`pstack/`（確認commit `bf0c7cd80abdbf7fe47b634978a7d1b4071f71a7`）。
  `skills/reframe/SKILL.md`は同commitにないため、確認commit `9e278fe4d4ecd8bfe98b1b79bf4be662efb338cc`の内容を使った。
- 取り込んだ資料:
  - `skills/principle-never-block-on-the-human/SKILL.md`、`skills/bro/SKILL.md`、`skills/sharpen/SKILL.md`、`skills/reframe/SKILL.md`。
  - `skills/poteto-mode/playbooks/investigation.md`。
  - `skills/poteto-mode/SKILL.md`と`skills/poteto-mode/playbooks/`の構成。
  - `skills/poteto-mode/playbooks/multi-phase-plan.md`、`opening-a-pr.md`、`babysit.md`、`shipping.md`。
  - `skills/show-me-your-work/SKILL.md`、`skills/figure-it-out/SKILL.md`、`skills/principle-prove-it-works/SKILL.md`。
  - `skills/blast-radius/SKILL.md`、`skills/ketchup/SKILL.md`。
  - `skills/poteto-mode/playbooks/eval.md`、`skills/poteto-mode/playbooks/authoring-a-skill.md`の評価に関する文。
  - `skills/poteto-mode/playbooks/bug-fix.md`、`feature.md`、`refactoring.md`、`perf-issue.md`、`hillclimb.md`、`prototype.md`、`visual-parity.md`。
- 取り込み先:
  - `skills/atk-mode/SKILL.md`（入口が作業の種類から手順書を1つ選ぶ構成）。
  - `skills/confirm-with-user/SKILL.md`（認可された範囲の可逆な技術判断は先に進めてから示す）。
  - `skills/interpret-user-input/SKILL.md`（通じなかった説明を平易に言い直す、調査だけの依頼の成果物の境界）。
  - `skills/draft-wi/SKILL.md`（最も元に近い資料へ戻る、第三者が合否を判定できる条件を置く）。
  - `skills/intake-request/SKILL.md`の手順4（問題の候補と見分ける兆候、専門用語での言い直し、隣接分野、依頼を広げずに深める問い、実験で決まる選択の試作）。
  - `skills/write-plan/SKILL.md`（調査だけの依頼は計画もcommitも作らずに終える）。
  - `skills/write-plan/`（`SKILL.md`・`references/plan-format.md`）（1行を1つの作業単位とし証拠と対にする、記録の原本を1つにする）。
  - `skills/report-to-user/SKILL.md`、`skills/report-progress/SKILL.md`、`skills/report-transition/SKILL.md`（進捗・判断・報告の原本を1つの作業記録にする）。
  - `skills/report-to-user/`（`SKILL.md`・`references/report-formats.md`）と`skills/report-evidence-and-uwi/SKILL.md`（ユーザーの判断を待つ項目を報告の本文だけで決められるように書く）。
  - `skills/verify-changes/SKILL.md`（簡単に成功しすぎたときは観測の方法を先に確かめる、安全の根拠になる1つの事実を確かめる、検証結果の3値）。
  - `skills/publish-changes/SKILL.md`（PRの本文は短い説明にする）。
  - `skills/publish-changes/SKILL.md` と `skills/publish-ci/references/ci.md`（既知の修正を1回のpushへまとめる、自動マージの予約はマージの完了ではない）。
  - `skills/refine-prompt/SKILL.md`、`skills/prompt-trials/SKILL.md`、`skills/prompt-trials/references/refine-prompt-trials.md`。
    評価の入力に評価と分かる語や他の候補の存在を含めない。
    成果物から採点する。
    盲検の採点担当が1回で採点する。
    構造のある対象だけケースを作る。
  - `skills/process-wi/SKILL.md`の「3. 実装」手順1と同節末尾。
    先に終えないと他が進まない工程を先に終える。
    整理は、構造を動かす前に今の挙動を固定する。
    速くする作業は実測の基準値から始める。
    繰り返して改善する作業は、1回に1つだけ変えて1回測る。
    試作は、決める問いがあるときだけ作る。
  - `skills/verify-changes/SKILL.md`「見た目の完全一致の検収」（移行の前に比較の基準を作り、移行の間は比較の基準と仕組みを変えない）。
- 改変: 該当の文を日本語へ翻訳し、既存の規範の手順へ要約・再構成して組み込んだ。
  目的の変更と公開の操作に事前の承認を求める条件を加えた。
- 許諾: [MIT License](https://github.com/cursor/plugins/blob/bf0c7cd80abdbf7fe47b634978a7d1b4071f71a7/pstack/LICENSE)。

```text
MIT License

Copyright (c) 2026 Lauren Tan

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

- 原典: [michael-denyer/pstack-claude](https://github.com/michael-denyer/pstack-claude/tree/f1209c06a3fdebd7856dda467f8871dfb2ddc1ed/plugins/pstack)の`plugins/pstack/`（確認commit `f1209c06a3fdebd7856dda467f8871dfb2ddc1ed`、バージョン0.9.139）。
  pstackをClaude Code向けに移植したものである。
- 取り込んだ資料と取り込み先:
  - `skills/arena/SKILL.md`、`skills/swarm/SKILL.md`、`skills/architect/SKILL.md`。
    取り込み先は`skills/delegate/SKILL.md`である（候補には課題だけを渡す、起動の前に比べ方を決める、構造の違う案を2つ以上作ってから統合する）。
  - `skills/poteto-mode/playbooks/orchestrate.md`、`skills/principle-guard-the-context-window/SKILL.md`。
    取り込み先は`skills/delegate/SKILL.md`である。
    1単位を検収まで通してから並行に広げる、委譲の仕組みの費用を数える。
  - `skills/poteto-mode/playbooks/session-pickup.md`。
    取り込み先は`skills/work-contract/SKILL.md`「圧縮と再開の後の復元」と`skills/delegate/`（`SKILL.md`・`references/delegation-recovery.md`）と`skills/delegate-continuation/SKILL.md`である。
    再開の起点を自分で持ち、前の記録を読んでやり直さない。
    残る作業に関わる主張だけを確かめ直し、前の自己申告の成功を証拠にしない。
    引き継いだものとやり直したものを分けて報告する。
  - `skills/ketchup/SKILL.md`。
    取り込み先は`skills/report-progress/SKILL.md`「進捗報告」（ユーザーは自分の最後の発話までを覚えている前提で書く）。
  - `skills/poteto-mode/references/codex-tools.md`。
    取り込み先は`skills/host-codex/SKILL.md`（ツールの対応表の形式だけ）。
- 改変: 日本語へ翻訳し、既存の委譲と復元の手順へ要約・再構成して組み込んだ。
- 許諾: [MIT License](https://github.com/michael-denyer/pstack-claude/blob/f1209c06a3fdebd7856dda467f8871dfb2ddc1ed/LICENSE)。

```text
MIT License

Copyright (c) 2026 Lauren Tan
Copyright (c) 2026 Michael Denyer

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Tabler Icons

- 原典: [tabler/tabler-icons](https://github.com/tabler/tabler-icons/blob/a1422751964ae9c7d9acb5c8d9a7a9c1ff0f8192/LICENSE)（確認commit `a1422751964ae9c7d9acb5c8d9a7a9c1ff0f8192`）。
- 取り込んだ素材（`icons/outline/`）:
  - `activity`、`alert-triangle`、`check`、`chevron-down`、`chevron-left`、`chevron-right`、`chevrons-down`、`chevrons-up`。
  - `clipboard-list`、`copy`、`folder-open`、`link`、`plus`、`search`、`settings`、`trash`、`x`。
  - `dashboard`（`icon-gauge`）、`messages`（`icon-messages-square`）、`refresh`（`icon-refresh-cw`）。
- 取り込み先: `agent_toolkit/_atk/serve/static/icons.svg`。
  図形は変えず、共通の寸法と線の描画を使うためSVGを同一文書用のシンボルにまとめた。

```text
MIT License

Copyright (c) 2020-2026 Paweł Kuna

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
