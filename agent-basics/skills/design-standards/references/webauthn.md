# WebAuthnの属性と仕様

パスキー設計（`agent-basics:design-standards/references/data-contracts.md`「パスキーの登録・認証・復旧」）で前提とするWebAuthn属性の仕様を示す。

- 資格情報は登録時の[RP ID](https://www.w3.org/TR/webauthn-3/#relying-party-identifier)に結び付き、親ドメインを選ぶと配下のサブドメインからも要求できる。
- `userVerification: "preferred"`はUVなしでも成功しうる仕様であり、条件付きの自動作成ではUP・UVが付かない場合がある。
