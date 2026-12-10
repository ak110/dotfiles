# dotfilesの導入の補足

miseの自動導入に失敗した場合の手順を示す。

## miseの手動導入

`update-dotfiles`はmiseが見つからないとき、自動で導入する。
ネットワーク制限などで失敗した場合は、手動で導入してから`update-dotfiles`を再実行する。

Linuxでは次を実行する。

```bash
curl -fsSL https://mise.run | MISE_INSTALL_PATH="$HOME/.local/bin/mise" sh
```

Windows（PowerShell）では次を実行する。

```powershell
winget install jdx.mise
```
