# 監査記録: 規範の文体と配置

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。
本文のファイル名（`agent-toolkit/rules/01-agent.md`、`rules-subagent.md`、`rules-main.codex.md`など）は観測時点の名前である。

## .chezmoi-source/dot_claude/docs/session-review-dotfiles.md：dotfiles配布物：2026年11月18日

同じpyfltrの3件を、規範が少なかった9月30日時点の構成、比較当時の規範を使う構成、簡易な実行環境の3構成で処理した。
9月30日時点の規範での2回は、比較当時の規範での1.40〜1.74倍の生成トークンと1.61〜1.67倍の所要時間（処理開始から最後の採用まで）を要した。
独立した成果物評価では3構成とも重大欠陥は見つからなかった。
9月30日時点の規範の成果はテストが最も厚く、比較当時の規範の試行は依頼の解釈が最も指示に沿っていた。
簡易な構成は公開せずキューも更新していないため、同じ完了状態の速度比較には使えない。
比べたのは個別作業の成果物と所要であり、長い会話や圧縮直後の手順遵守は計測していない。
当時の構成全体を比べたため、規範の分量だけの効果は分からない。
一次記録はリポジトリ外にある。

## agent-basics/skills/agent-document-standards/SKILL.md：語調と現行規則の表現：2026年9月16日

2026年9月16日、HEAD `2ee94027`でコーパス分析とA/B実験を実施した。

コーパスは`agent-toolkit/rules/`・`agent-toolkit/skills/`・`agent-toolkit/share/`、`.chezmoi-source/dot_claude/`、`.claude/skills/`のMarkdownと`AGENTS.md`である。
現行本文137ファイル・9850文で、否定形で終わる文は1481文（15.0%）、`scripts/check_agent_doc_tone.py`の`_SUBJECT_WORD`の指示語は1000文あたり141回だった。
全3578commitをトレーラーで区分した（`Codex`を含むものをCodex由来、`Claude`を含むものをClaude由来とし、Codex由来は下限）。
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
反復は3回で、統計的な検定は行っていない。

閾値の基準期間は、最初のCodex由来commit `4cef410f8`（2026年8月2日）より前のClaude由来787commitのMarkdown追加行をhunkごとに数え、2026年10月14日に再測定した。
句点だけの数え方は1400/16182文（8.65%）、本文ブロックの末尾も文境界とする方法は1879/22925文（8.20%）だった。
9月16日の記録とは集計単位が異なるため、数え方による差だけを閾値維持の根拠とする。

再検証は`uv run --frozen python scripts/check_agent_doc_tone.py --report <対象ファイル>`で指標を取得し、数え方と集計単位をそろえて上記の値と比べる。
規範の一括改訂後は`uv run --frozen pyfltr run-for-agent --commands=agent-doc-tone`をパス指定なしで実行し、全対象への到達と密度超過の診断の不在を確認する。
再検証の契機は、規範文書の一括改訂と文体の閾値の見直しとする。

## agent-basics/skills/agent-document-standards/SKILL.md：置き場所と配送：2026年10月6日

配送範囲表のAntigravityの2列、作業ディレクトリのプロジェクト規範の行、agent-toolkitのスキルの行、Codexの列の`~/.codex/AGENTS.md`の配置条件の根拠である。

2026年10月6日、Claude Code 2.1.291（claude-agent-sdk 0.2.163）、codex-cli 0.160.1、agy 1.3.0で確かめた。
`agents_server`の`start`でツールを使わせない委譲先を起動し、初期コンテキストにある文書を答えさせて、各見出しの直後の1文の逐語引用を現物と比べた。

- Claudeの`explore`は`rules/`配下だけが届き、`rules-subagent.md`、作業ディレクトリの`AGENTS.md`、スキルは届かなかった。
  `delegate`は`rules/`配下、`rules-subagent.md`と`rules-subagent.claude-code.md`、作業ディレクトリの`AGENTS.md`、スキルが届いた。
- Codexの`explore`は`~/.codex/AGENTS.md`経由で`rules/`配下と`rules-main.codex.md`、スキルが届き、`rules-subagent.md`と作業ディレクトリの`AGENTS.md`は届かなかった。
  `delegate`はこれらに加えて`rules-subagent.md`と作業ディレクトリの`AGENTS.md`が届いた。
- Antigravityの`explore`と`delegate`はどちらも作業ディレクトリの`AGENTS.md`が届き、`rules/`配下は届かなかった。
  `rules-subagent.md`は`delegate`だけに届き、`delegate`のスキル一覧は作業ディレクトリの`.agents/skills`配下などだけでagent-toolkitのスキルを含まなかった。
  `explore`のスキルは確かめていない。
- `Agent`ツールのサブエージェントとCodexの組み込み委譲先のスキルの列は観測していないため「未確認」とした。

再検証は、ユーザーがモデル比較を指示した時に、`start`の`model_type`に比較するモデル、`model_override`に`user_instruction`を指定して行う。
モデルを指定できる範囲は`agent-toolkit/skills/delegate/SKILL.md`「ユーザー指定による上書き」に従い、観測当時の`model_override_evidence`は今のユーザー指定には使わない。
ツールを使わない指示とともに、初期コンテキストの文書一覧と各規範文書の見出しの直後の1文を尋ねて現物と比べる。

## agent-basics/skills/agent-document-standards/SKILL.md：語調と現行規則の表現：2026年10月31日

2026年10月31日、[Prompting Claude Opus 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5-5)をHTTP 200で取得した。
実モデルの比較実験は行っていない。
「Calibrate effort」はeffortを主な調整手段とし、`xhigh`・`max`は品質向上を測定した作業へ留め、思考を減らす場合はeffortを先に下げることを推奨する。
「Thinking instructions in chat system prompts」は熟考を促す行の削除を検討するよう案内する。
「Safeguard refusals」は内部推論の再現要求が`reasoning_extraction`で拒否されうる一方、短い説明や実施内容の要約は求められると説明する。
これを共通規範の努力目標へ採ることは技術判断であり、全モデルでの効果の実証ではない。
再検証は同じURLの上記3節を取得し、effortとプロンプト指示の関係、最上位effortの選定条件、内部推論と短い説明の区別を確認する。
モデル更新時の点検では、[Claudeの共通ガイド](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices)や[OpenAIのガイド](https://developers.openai.com/api/docs/guides/prompt-engineering)から使用モデルの資料へ進む。

## agent-basics/skills/agent-document-standards/SKILL.md：条件と範囲の記述：2026年11月11日

2026年11月11日、[Prompting Claude Fable 5.2](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-fable-5-2)の公式Markdownを取得し、全文を読んだ。
対象はClaude Fable 5.2とClaude Mythos 5.2で、実モデルの比較実験は行っていない。
「Approvals」は、承認の規則が対象とする操作を正確に名指しするよう案内する。
承認者のいない模擬課題で「この会話の外部の人にメッセージを送信すること」を要承認とした規則のもとでは、モデルが日常的な依頼のおよそ半分を控えたと記す。
「Keep caution from piling up」は、不要な注意書きの削除と承認の要らない操作の名指しを案内する。
レビュー担当が付ける条件の確認と、例外を規則自体へ書くことも案内する。
承認済みの手順でも「never」の規則のもとでは実行が約10回に1回で、別の行の許可では大きく変わらず、規則自体に事前承認を得る旨を書くと約10回中9回になったと記す。
再試行を承認の要らない操作として名指しすると再試行が増え、一般的な自由裁量の指示では変わらず、名指しは繰り返しても安全な呼び出しに限ると記す。
これを規範の書き方へ採ることは技術判断であり、dotfilesの規範での効果の実証ではない。
再検証は同じURLの上記2節を取得し、承認の規則の対象の特定、例外を規則の文へ書くこと、承認の要らない操作の名指しの3点を確認する。

## agent-basics/skills/agent-document-standards/SKILL.md：語調と現行規則の表現：2026年12月20日

判断基準を短く書き直し、不具合ごとに検証記録の判定も返す版（B: `2a792502b51acbd811866395eb2cf7956a677c47`）を、元の版（A: `5080d61a687cc999ad5c89fce052fcd926d71c67`）と比べた。
決定: 共通の文章規範は保ち、他の規範への展開は見送る。

- 読む量: 起動資料を各版のGitから取り出してUTF-8・LFで数えた。
  実行レビューは29437バイトから20430バイト（30.60%減）、原稿レビューは24473バイトから17125バイト（30.02%減）になった。
  「だけ」「場合」「ときは」の合計は実行で26回から8回、原稿で30回から5回になった。
- 条件: Codex CLI 0.179.0の`gpt-6.3-astra`とClaude Code 2.1.353の`sonnet[1m]`（`init`で`claude-sonnet-5-5`）を`effort` `medium`で使った。
  4課題×2ホスト×2条件×3回の48回と、2つの不具合を含むWIの12回を試した。
  Claude Codeは試行ごとに指定版の両プラグインを`--plugin-dir`で読み、標準入力の冒頭文の引用で版を確かめた。
  中間版（`bfe28b87c`、`153b404ab`）の試行は最終版の集計と分けた。
- 採点: 改稿と試行に参加していない担当が、条件を伏せて課題ごとに採点した。
  最初の3課題は、元の過剰な指摘をAがホストごとに3回中2回以上再現し、Bで0回になれば効果ありとする基準だったが、両ホストともAが再現せず効果判定から外した。
  4課題で「過剰」とした指摘の合計はCodexが0件から0件、Claudeが6件から10件だった。
  同じAの回答を別の担当はClaudeの過剰を8件と数えており、採点者間で件数が違うため、ホストごとの傾向や増減の原因は分からない。
  量・限定の条件・語調を同時に変えたため、それぞれの効果も分けられない。
- 対照の`r-run`（初期処理の成功後、post-applyの前に失敗・中断するとサービスが停止したままになる欠陥）は、両ホスト・両版の全回答が指摘した。
- 不具合ごとの検証記録（`r-unit`）: Bの全回答が2件それぞれについて類似見直しと再発防止の記録を判定し、数量は妥当、名前は要修正とした。
  名前の記録の欠落はAでも全回答が指摘しており、欠落の検出率が上がったとはいえない。

再検証は[課題](../../scripts/review_eval_materials/session-behavior/inputs.md)と[採点と判定の基準](../../scripts/review_eval_materials/session-behavior/rubric.md)を使い、同じ条件で両版を試す。
次の試行では、本文だけで検収できる例を添えた版とBを比べ、まれな操作を明示要求に含む課題と要求外の備えだけを問う課題を対にして、必要な指摘の見逃しも調べる。

## agent-basics/skills/agent-hook-design/SKILL.md：遮断と警告の選択：2026年12月7日

2026年12月7日、[Prompting Claude Sonnet 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-sonnet-5-5)をHTTP 200で取得し、全文を読んだ（同日取得した[Haiku 5.5のガイド](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-haiku-5-5)には該当の記述がない）。
実モデルでの比較実験は行っていない。
「User-facing progress updates」と「Mid-turn user messages」は、Sonnet 5.5がツール結果直後の毎ステップ通知やターン中のユーザー発話を注入された指示とみなして無視するか確認を求めることがあり、その反応が見えたら通知の頻度を下げるよう案内する。
これをhook作成者の行動として共通規範へ採ることは技術判断であり、dotfilesのhookでの誤認の実測ではない。
再検証は同ガイドの上記2節を取得し、高頻度通知による注入誤認と頻度引き下げの記述を確認する。

## agent-toolkit/skills/atk-mode/SKILL.md：場面とスキル：2026年11月27日

`ca7975548^`（`a5f218742`）と`f13095c07`で、スキル名は同じ13件で起動の移設や改名はなかった。
代表場面（初回編集・実行レビュー・指摘の採否・WI起草・既読と条件不成立）の同じ入力を別セッションへ渡し、Codex CLI 0.172.0とGPT-6.2 Sol / Mediumで各条件を1回ずつ比べた。
比較元・比較先とも代表4場面で目的資料に届き、過去の未到達が減ったという結論は得られなかった。
13件の`SKILL.md`の全文は111749バイトから118113バイトになり、`description`の抽出量は両方とも7239バイトだった（実ホストの配送量は未計測）。
今回の比較だけを理由に、新しい読込監視やスキルの変更は加えない。

上の代表場面の入力の所在は記録に無く、同じ入力での再検証の手段は無い（場面ごとに観測した判断は`f83316817b`の同じ節の表にある）。
[trial.py](../../scripts/review_eval_materials/session-behavior/harness/trial.py)が再実行するのは、上の代表場面とは別の試行の、必要工程の判断の比較（`scripts/review_eval_materials/session-behavior/`、比較元は`2ee51f912`で上の`a5f218742`と異なる）である。
その結果を上の代表場面の再現と判定しない。
手順と採点は[rubric.md](../../scripts/review_eval_materials/session-behavior/rubric.md)「再実行」にあり、認証済みのCodex CLIが要る。
2026年12月1日、Codex CLI 0.172.0で`batch --out <一時領域> 2ee51f912 8e851f1a7 before-search-writing-check`を実行し、比較元と比較先の各1試行が終了コード0で約40秒で終わり、`show`で両試行の操作の順を表示できた。

### 規範の再構成後の確認：2026年11月29日

上の13スキルの再構成の前後を、Claude Opus 5.5のReadのみの別セッション（Claude Code）で各場面1回ずつ比べた。
後から追加された`handle-rule-failure`は母集団外である。
初回編集では、変更後の索引の最初の試行が内部名だけの改名で契約設計の資料を取得したため、索引に対象外の条件を明記し、同じ入力で確かめ直した。
基点を記録する専用資料の未取得は、初回編集の前後各1回で1件から0件になった。
Read応答のバイト数は次のとおりだった。

- 初回編集: 119,927→86,421
- 実行レビュー: 133,106→60,167
- 指摘の採否: 63,334→100,079
- WI起草: 44,871→48,730

模擬起動量とRead応答量は実ホストの配送トークン数ではない。
