param([Parameter(Mandatory)][string]$Documents)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$loader = 'if (Test-Path -LiteralPath "$env:USERPROFILE\AppData\Roaming\dotfiles\mouse_prompt.ps1") { . "$env:USERPROFILE\AppData\Roaming\dotfiles\mouse_prompt.ps1" }'
foreach ($edition in 'WindowsPowerShell', 'PowerShell') {
    $directory = Join-Path $Documents $edition
    $path = Join-Path $directory 'Microsoft.PowerShell_profile.ps1'
    [void][IO.Directory]::CreateDirectory($directory)
    $encoding = [Text.UTF8Encoding]::new($false)
    if ([IO.File]::Exists($path)) {
        $reader = [IO.StreamReader]::new($path, $encoding, $true)
        try {
            $content = $reader.ReadToEnd()
            $encoding = $reader.CurrentEncoding
        } finally {
            $reader.Dispose()
        }
        if (($content -split '\r?\n') -contains $loader) { continue }
        if ($content.Contains('# SIG # Begin signature block') -or $content.Contains([char]0)) {
            throw "署名または文字コードを確認してください。プロファイルを変更できません: $path"
        }
    }
    [IO.File]::AppendAllText($path, "`r`n$loader`r`n", $encoding)
}
