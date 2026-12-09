# 方針・意向: ユーザーが使うatkの入口

[設計コンセプト集](concepts.md)

atkの入口（サブコマンド、オプション、画面）を変える・残す・撤去する時と、その要否を判断する時に、担当（起草、implement、bugfix、レビュー、atkの改修）は判断の前に本書を読む。
本書は、ユーザーが実際に使う入口と、エージェントが自由に変えてよい入口を分ける。

## ユーザーが使う入口

2026年12月7日のユーザーの発話の要旨である。

- 基本は`atk serve`の画面だけを使う。
- 画面の改修がまだ及ばない所と自動化のため、`atk config`や`atk wi list`などを部分的に使う。
  理想は`atk serve`で済むことだが、当面は残す。
- `atk wi process-loop`は、サービスとしての起動と、ときどきの`atk wi process-loop run`・`stop`だけを使う。
  他の操作は`/intervene`経由で扱い、ユーザーは直接使わない。
- `atk lane`は使わない。
- 別環境からWIを移すbatファイルで、次の組を使う。
  `--target-repo`は複数付ける（例: `--target-repo=github.com/ak110/dotfiles --target-repo=github.com/ak110/pyfltr --target-repo=github.com/ak110/pytilpack`）。
  - `atk wi list --pull <FILTER>`
  - `atk wi show --all --skip-pull <FILTER>`
  - `atk wi rm --all --skip-pull <FILTER>`

## 画面の表示

- `atk serve`のWI一覧のラベル列（状態のチップを並べる列）は幅を狭く保ち、ユーザーが求めた情報だけを置く。
  エージェントが補った要件で種類を足さない（2026年12月8日のユーザー指摘「この列は幅を狭く保って、余計な情報勝手に足すなって何度も言ってるでしょ」。同じ趣旨の是正は12月2日〜6日にもあった）。

## 変更の扱い

- 上の一覧に無い入口は、エージェントが使い勝手と保守性で自由に変えてよい。
- 上の一覧にある入口を変える時は、互換を保つか、移行の案内を同じ公開に含める。
  動作を大きく変える時の確認は[確認と承認](concepts-confirmation-decisions.md)に従う。
