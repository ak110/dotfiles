# Dockerfile

Dockerfileとコンテナー設定で再現性欠落・特権実行・シグナル未到達を防ぐ基準を示す（hadolint診断と併用する）。

## ベースイメージ・キャッシュ・サプライチェーン保護

- 先頭の`# syntax=docker/dockerfile:1`等でBuildKit安定フロントエンドを指定する（厳密再現が要る場合は固定して更新手段を定める）。
- ベースイメージは変動による破損を防ぐため`latest`（`DL3007`）を使わずタグを明示（`DL3006`）する。
  `image:tag@sha256:...`固定や`lts`タグを更新ツール（なければ`agent-basics:coding-standards/references/dependencies.md`「外部依存のバージョン追従」）で更新する。
- BuildKitキャッシュマウント（`RUN --mount=type=cache,...`、Debian系APTは`docker-clean`削除と`sharing=locked`）でビルドを短縮する。
- `apt-get install`には不要パッケージ混入を防ぐため`--no-install-recommends`（`DL3015`）を付ける。
  コンテナー内パッケージマネージャーでも公開待機設定を有効化し、自前パッケージ導入時は`agent-basics:coding-standards/references/dependencies.md`「公開待機設定」に従う。

## 実行時設定とhadolint

- 権限昇格被害を抑えるため`root`以外のユーザーで実行し（`DL3002`）、シグナルをプロセスへ届けるため`ENTRYPOINT`は配列形式で書く（`DL3025`）。
- `HEALTHCHECK`はWebサーバー・常駐デーモンに設定して単発CLIイメージでは省き、可変設定は`ENV`で初期値を定義し、hadolint抑制は最小範囲に限定する。
