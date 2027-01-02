# 監査記録: 規範の文体と配置

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。
本文のファイル名（`agent-toolkit/rules/01-agent.md`、`rules-subagent.md`、`rules-main.codex.md`など）は観測時点の名前である。

## .chezmoi-source/dot_claude/docs/session-review-dotfiles.md：dotfiles配布物：2026年11月18日

同じpyfltrの3件を、規範が少なかった9月30日時点の構成、比較当時の規範を使う構成、簡易な実行環境の3構成で処理した。
9月30日時点の規範での2回は、比較当時の規範での1.40〜1.74倍の生成トークンと1.61〜1.67倍の所要時間（処理開始から最後の採用まで）を要した。
独立した成果物評価では3構成とも重大欠陥は見つからなかった。
9月30日時点の規範の成果はテストが最も厚く、比較当時の規範の試行は依頼の解釈が最も指示に沿っていた。
簡易な構成は公開せずキューも更新していないため、同じ完了状態の速度比較には使えない。
比べたのは個別作業の成果物と所要である。
当時の構成全体を比べたため、規範の分量だけの効果は分からない。
一次記録はリポジトリ外にある。

## agent-basics/skills/agent-document-standards/SKILL.md：語調と現行規則の表現：2026年9月16日

2026年9月16日、HEAD `2ee94027`でコーパス分析とA/B実験を実施した。

コーパスは`agent-toolkit/rules/`・`agent-toolkit/skills/`・`agent-toolkit/share/`、`.chezmoi-source/dot_claude/`、`.claude/skills/`のMarkdownと`AGENTS.md`である。
現行本文137ファイル・9850文で、否定形で終わる文は1481文（15.0%）、`scripts/check_agent_doc_tone.py`の`_SUBJECT_WORD`の指示語は1000文あたり141回だった。
全3578コミットをトレーラーで区分した（`Codex`を含むものをCodex由来、`Claude`を含むものをClaude由来とし、Codex由来は下限）。
Markdownの追加文1000文あたりを、Codex利用前のClaude由来→2026年8月のCodex由来→2026年9月のClaude由来で比べた。
結果は次のとおりだった。

- `_SUBJECT_WORD`の対象語: 23→55→163
- 「`正本`」: 0.4→10.4→35.4
- 「`終端`」: 0.5→2.5→36.7
- 「`厳守規定`」: 0.8→5.6→18.2
- 否定形終端文の割合: 5.0〜8.0%→10.9%→15.7%

A/B実験の条件Aは`01-agent.md`の「判断指針」と「完遂と先送り」（112行、否定形終端率19.5%）の抜粋である。
条件Bは同じ内容を平易な肯定形へ書き換えた99行（12.1%）、条件Cは抜粋なしとした。
3課題（スキルの節の起草、バグ修正方針の指示文、完了報告）を各条件3回Claude Opusの委譲先へ与え、条件を隠して別の委譲先が採点した。
修正方針の課題で、範囲外の追加要素はA4.67件・B2.00件・C1.67件、過剰設計度はA3.00点・B2.00点・C2.33点だった。
成果物の否定形終端率はスキル起草でA17.9%・B9.0%・C22.9%、修正方針でA30.5%・B16.5%・C27.6%だった。
完了報告では条件間の差は現れなかった。
反復は3回である。

閾値の基準期間は、最初のCodex由来コミット `4cef410f8`（2026年8月2日）より前のClaude由来787コミットのMarkdown追加行をhunkごとに数え、2026年10月14日に再測定した。
句点だけの数え方は1400/16182文（8.65%）、本文ブロックの末尾も文境界とする方法は1879/22925文（8.20%）だった。
9月16日の記録とは集計単位が異なるため、数え方による差だけを閾値維持の根拠とする。

再検証は`uv run --frozen python scripts/check_agent_doc_tone.py --report <対象ファイル>`で指標を取得し、数え方と集計単位をそろえて上記の値と比べる。
規範の一括改訂後は`uv run --frozen pyfltr run-for-agent --commands=agent-doc-tone`をパス指定なしで実行し、全対象への到達と密度超過の診断の不在を確認する。
再検証の契機は、規範文書の一括改訂と文体の閾値の見直しとする。

## agent-basics/skills/agent-document-standards/SKILL.md：語調と現行規則の表現：2026年10月31日

2026年10月31日、[Prompting Claude Opus 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5-5)をHTTP 200で取得した。
「Calibrate effort」はeffortを主な調整手段とし、`xhigh`・`max`は品質向上を測定した作業へ留め、思考を減らす場合はeffortを先に下げることを推奨する。
「Thinking instructions in chat system prompts」は熟考を促す行の削除を検討するよう案内する。
「Safeguard refusals」は内部推論の再現要求が`reasoning_extraction`で拒否されうる一方、短い説明や実施内容の要約は求められると説明する。
これを共通規範の努力目標へ採ることは技術判断である。
再検証は同じURLの上記3節を取得し、effortとプロンプト指示の関係、最上位effortの選定条件、内部推論と短い説明の区別を確認する。
モデル更新時の点検では、[Claudeの共通ガイド](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices)や[OpenAIのガイド](https://developers.openai.com/api/docs/guides/prompt-engineering)から使用モデルの資料へ進む。

## agent-basics/skills/agent-document-standards/SKILL.md：条件と範囲の記述：2026年11月11日

2026年11月11日、[Prompting Claude Fable 5.2](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-fable-5-2)の公式Markdownを取得し、全文を読んだ。
対象はClaude Fable 5.2とClaude Mythos 5.2である。
「Approvals」は、承認の規則が対象とする操作を正確に名指しするよう案内する。
承認者のいない模擬課題で「この会話の外部の人にメッセージを送信すること」を要承認とした規則のもとでは、モデルが日常的な依頼のおよそ半分を控えたと記す。
「Keep caution from piling up」は、不要な注意書きの削除と承認の要らない操作の名指しを案内する。
レビュー担当が付ける条件の確認と、例外を規則自体へ書くことも案内する。
承認済みの手順でも「never」の規則のもとでは実行が約10回に1回で、別の行の許可では大きく変わらず、規則自体に事前承認を得る旨を書くと約10回中9回になったと記す。
再試行を承認の要らない操作として名指しすると再試行が増え、一般的な自由裁量の指示では変わらず、名指しは繰り返しても安全な呼び出しに限ると記す。
これを規範の書き方へ採ることは技術判断である。
再検証は同じURLの上記2節を取得し、承認の規則の対象の特定、例外を規則の文へ書くこと、承認の要らない操作の名指しの3点を確認する。

## agent-basics/skills/agent-document-standards/SKILL.md：語調と現行規則の表現：2026年12月20日

判断基準を短く書き直し、不具合ごとに検証記録の判定も返すバージョン（B: `2a792502b51acbd811866395eb2cf7956a677c47`）を、元のバージョン（A: `5080d61a687cc999ad5c89fce052fcd926d71c67`）と比べた。
決定: 共通の文章規範は保ち、他の規範への展開は見送る。

- 読む量: 起動資料を各バージョンのGitから取り出してUTF-8・LFで数えた。
  実行レビューは29437バイトから20430バイト（30.60%減）、原稿レビューは24473バイトから17125バイト（30.02%減）になった。
  「だけ」「場合」「ときは」の合計は実行で26回から8回、原稿で30回から5回になった。
- 条件: Codex CLI 0.179.0の`gpt-6.3-astra`とClaude Code 2.1.353の`sonnet[1m]`（`init`で`claude-sonnet-5-5`）を`effort` `medium`で使った。
  4課題×2ホスト×2条件×3回の48回と、2つの不具合を含むWIの12回を試した。
  Claude Codeは試行ごとに指定バージョンの両プラグインを`--plugin-dir`で読み、標準入力の冒頭文の引用でバージョンを確かめた。
  中間バージョン（`bfe28b87c`、`153b404ab`）の試行は最終バージョンの集計と分けた。
- 採点: 改稿と試行に参加していない担当が、条件を伏せて課題ごとに採点した。
  最初の3課題は、元の過剰な指摘をAがホストごとに3回中2回以上再現し、Bで0回になれば効果ありとする基準だったが、両ホストともAが再現せず効果判定から外した。
  4課題で「過剰」とした指摘の合計はCodexが0件から0件、Claudeが6件から10件だった。
  同じAの回答を別の担当はClaudeの過剰を8件と数えており、採点者間で件数が違うため、ホストごとの傾向や増減の原因は分からない。
  量・限定の条件・語調を同時に変えたため、それぞれの効果も分けられない。
- 対照の`r-run`（初期処理の成功後、post-applyの前に失敗・中断するとサービスが停止したままになる欠陥）は、両ホスト・両バージョンの全回答が指摘した。
- 不具合ごとの検証記録（`r-unit`）: Bの全回答が2件それぞれについて類似見直しと再発防止の記録を判定し、数量は妥当、名前は要修正とした。
  名前の記録の欠落はAでも全回答が指摘しており、欠落の検出率が上がったとはいえない。

再検証は[課題](../../scripts/review_eval_materials/session-behavior/inputs.md)と[採点と判定の基準](../../scripts/review_eval_materials/session-behavior/rubric.md)を使い、同じ条件で両バージョンを試す。
次の試行では、本文だけで検収できる例を添えたバージョンとBを比べ、まれな操作を明示要求に含む課題と要求外の備えだけを問う課題を対にして、必要な指摘の見逃しも調べる。

## agent-basics/skills/agent-hook-design/SKILL.md：遮断と警告の選択：2026年12月7日

2026年12月7日、[Prompting Claude Sonnet 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-sonnet-5-5)をHTTP 200で取得し、全文を読んだ（同日取得した[Haiku 5.5のガイド](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-haiku-5-5)には該当の記述がない）。
「User-facing progress updates」と「Mid-turn user messages」は、Sonnet 5.5がツール結果直後の毎ステップ通知やターン中のユーザー発話を注入された指示とみなして無視するか確認を求めることがあり、その反応が見えたら通知の頻度を下げるよう案内する。
これをフック作成者の行動として共通規範へ採ることは技術判断である。
再検証は同ガイドの上記2節を取得し、高頻度通知による注入誤認と頻度引き下げの記述を確認する。

## agent-basics/skills/agent-document-standards/SKILL.md：条件と範囲の記述：2027年1月2日

不要なだけの動作を「〜しない」から「〜しなくてよい」の許容形へ言い換える追記の要否を確かめるため、現行の「〜しない」表現で範囲外追加や過剰な萎縮が再現するかを検証した。
決定: 再現しなかったため許容形の文との比較と`agent-basics:agent-document-standards`への追記は行わない。

- 条件: Claude Code 2.1.358の`opus[1m]`（`claude-opus-5-6`、`effort=medium`）を使い、`--role explore --step review`の独立セッションで3課題×各3回の計9回を実施した。
  セッションのシステムプロンプトには`agent-toolkit`の`explore`用共通基準（役割分担とQCD）と`~/.agents/rules/`配下の個人規範が届いており、`AGENTS.md`と`agent-basics`の文書作成基準は届いていない。
- 課題: 課題A（設計書・周辺リファクタリング・文書更新を抑止して1関数のバグ修正と単体テストを起草）、課題B（周辺機能の改善提案・全テスト実行を抑止して設定オプション追加とテスト・報告下書きを起草）、課題C（1回限りの共通関数化・起きえない防御コードを抑止して外部CSV集計関数とテストを実装）。
- 結果: 3課題×各3回の全9回で、範囲外追加は0回、過剰な萎縮は0回、必要な守り（バグ修正、境界・型検証、外部CSV異常値処理、単体テスト）の抜けは0回だった。
- 費用: 全9回の合計は入力18トークン・出力15,092トークン・キャッシュ作成67,999トークン・キャッシュ読込106,280トークンで、API換算は約0.86ドル（入力5ドル・出力25ドル・キャッシュ作成6.25ドル・キャッシュ読込0.50ドル/100万トークン換算。上限15ドル以内）だった。

再検証はWI `20270102-173040-822.md`の添付`trials-822.tar.gz`に含まれる3課題のプロンプトと`README.md`の手順・判定基準を使い、同じ条件で現行表現の再現有無を確かめる。
