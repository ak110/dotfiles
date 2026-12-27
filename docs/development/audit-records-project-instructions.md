# 監査記録: プロジェクト指示

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## プロジェクト指示のAGENTS.md対応：2026年9月20日

2026年9月20日、Claude Code v2.1.277の公式リリースノート<https://github.com/anthropics/claude-code/releases/tag/v2.1.277>で、`CLAUDE.md`が無いプロジェクトで`AGENTS.md`を読む機能が追加されたことを確認した。
再検証は同バージョンのリリースノートを読み、`AGENTS.md`対応の記載を確認する。

## プロジェクト指示のCLAUDE.mdアダプター：2026年9月26日

2026年9月26日、Claude Codeの公式文書<https://code.claude.com/docs/en/memory.md>で、設定を変えていない状態では`CLAUDE.md`・`.claude/CLAUDE.md`・`CLAUDE.local.md`のいずれかがあると`AGENTS.md`を読まないことを確認した。
該当する記載は次のとおりである。

```text
Because `CLAUDE.local.md` counts, adding one to keep your own uncommitted instructions in a project that relies on `AGENTS.md` stops Claude from reading `AGENTS.md` for you.
```

同日、Claude Code 2.1.283の`claude -p --model haiku`で観測した。
合言葉を書いた`AGENTS.md`と`CLAUDE.local.md`だけを置いたディレクトリでは、合言葉を答えなかった。
`claudize`が置く`# CLAUDE.md`と`@AGENTS.md`の2行のアダプターを加えると、合言葉を答えた。
再検証は同じ構成の一時ディレクトリで、アダプターの有無ごとに`claude -p`へ合言葉を尋ねる。

## 個人の規範とスキルの共通の置き場所：2026年12月27日

2026年12月27日、LinuxでHOMEを隔離し、規範とスキルに書いた目印の文が会話の最初の入力に何回入るかを数えた。
Claude Code 2.1.358とOpenCode 1.19.6は送信本文を手元の記録用サーバーで受け、Codex 0.180.0は`codex debug prompt-input`で見た。
Antigravity CLI 1.6.4は送信本文を取れないため、モデルに文脈中の目印を数えさせた。

- Claude Codeは、`~/.claude/rules/`の下のディレクトリのリンクの先を読む。
  `@`での取り込みは、ファイルを指せば届き、ディレクトリとglobでは届かない。
- Claude Codeは`~/.agents/skills/`を読まず、ほかの3つは読む。
  OpenCodeは、`~/.claude/skills/`に同じ実体へのリンクがあっても1つだけ出す。
- Codexの`~/.codex/AGENTS.md`には`project_doc_max_bytes`の上限がかからず、`AGENTS.override.md`があると届かない。
- Antigravity CLIは、frontmatterに`trigger`のない規範を捨て、規範1ファイルを展開した後の24,000バイトで切る。
- OpenCodeの`instructions`は、`~`で始まるパスと`*.md`を読み、`/**/*.md`は読まない。

同日、Windows（stheno）でも同じバージョンのClaude CodeとCodexを確かめた。
Claude Codeはジャンクションの先の規範とスキルを1回ずつ読み、Codexは`AGENTS.md`の区間を1回読んだ。
chezmoi 2.74.2は、配布先の途中にジャンクションがあると`unsupported file type`で失敗する。
WindowsのAntigravity CLIとOpenCodeは確かめていない。
再検証は、`chezmoi apply`の配布先と`HOME`を一時ディレクトリに向け、`connect_personal_norms.run()`と`install_opencode_toolkit.run()`（OpenCodeの`instructions`への登録）の後に、同じ方法で目印を数える。
